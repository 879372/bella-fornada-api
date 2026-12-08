import base64
import hashlib
import io
import json
import logging
import re
import zipfile
from datetime import datetime, time
from email.utils import formataddr

import requests
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.utils import timezone

from apps.fiscal.models import ConfiguracaoFiscal, DocumentoFiscal, InutilizacaoNumeracao
from .fiscal import FiscalService
from .filters import filter_period
from .errors import FiscalConfigurationError, FiscalError, FiscalValidationError
from .relatorio import gerar_relatorio_xmls_pdf
from .xml import access_key_from_xml, is_processed_authorized_xml

logger = logging.getLogger(__name__)
MAX_ZIP_BYTES = 20 * 1024 * 1024


def verificar_e_regularizar(config, inicio, fim, usuario=None):
    service = FiscalService()
    uncertain = filter_period(
        DocumentoFiscal.objects.filter(ambiente=config.ambiente),
        {'data_inicio': inicio.isoformat(), 'data_fim': fim.isoformat()}, 'created_at',
    ).exclude(status__in=[
        DocumentoFiscal.Status.AUTORIZADA, DocumentoFiscal.Status.CANCELADA,
        DocumentoFiscal.Status.INUTILIZADA,
    ]).order_by('created_at', 'pk')
    consulted_ids = set()
    for doc in uncertain:
        if service._needs_consultation(doc):
            service.consultar_situacao(doc, usuario=usuario, config=config)
            consulted_ids.add(doc.pk)
    authorized_without_full_xml = filter_period(
        DocumentoFiscal.objects.filter(
            ambiente=config.ambiente,
            status=DocumentoFiscal.Status.AUTORIZADA,
        ),
        {'data_inicio': inicio.isoformat(), 'data_fim': fim.isoformat()}, 'created_at',
    ).exclude(pk__in=consulted_ids).only('id', 'xml_conteudo', 'chave_acesso', 'ambiente')
    for doc in authorized_without_full_xml:
        if not doc.xml_conteudo or not is_processed_authorized_xml(bytes(doc.xml_conteudo)):
            service.consultar_situacao(doc, usuario=usuario, config=config)

    documents = filter_period(
        DocumentoFiscal.objects.filter(ambiente=config.ambiente),
        {'data_inicio': inicio.isoformat(), 'data_fim': fim.isoformat()}, 'created_at',
    ).exclude(status__in=[
        DocumentoFiscal.Status.AUTORIZADA, DocumentoFiscal.Status.CANCELADA,
        DocumentoFiscal.Status.INUTILIZADA,
    ]).order_by('created_at', 'pk')
    candidates = list(documents)
    # Valide todo o lote antes de iniciar qualquer inutilização na SEFAZ.
    blocked = [doc for doc in candidates if not FiscalService.invalidation_state(doc)[0]]
    if blocked:
        numbers = ', '.join(f'{doc.tipo} série {doc.serie or "—"} nº {doc.numero or "—"}' for doc in blocked[:10])
        raise FiscalError(
            f'Envio bloqueado: há {len(blocked)} documento(s) com erro ou situação fiscal não confirmada: {numbers}. '
            'Consulte ou reprocese esses documentos antes de enviar. Nenhuma numeração foi inutilizada nesta verificação.',
            http_status=409,
        )
    for doc in candidates:
        # Cada resultado confirmado fica salvo, mesmo se o próximo falhar.
        record = service.inutilizar_numeracao(
            tipo=doc.tipo, serie=doc.serie, ano=timezone.localtime(doc.created_at).year,
            numero_inicial=int(doc.numero), numero_final=int(doc.numero),
            justificativa='Numeração rejeitada não utilizada, regularizada antes do envio de XMLs ao contador.',
            usuario=usuario,
        )
        if record.status != InutilizacaoNumeracao.Status.INUTILIZADA or not FiscalService.inutilizacao_confirmada(record):
            raise FiscalError(
                f'Envio bloqueado: a SEFAZ não confirmou a inutilização de {doc.tipo} série {doc.serie} nº {doc.numero}. '
                'As inutilizações já confirmadas foram preservadas. Confira o histórico fiscal antes de tentar novamente.',
                http_status=409,
            )
    return len(candidates)


def compactar_xmls(config, inicio, fim, *, incluir_dados_relatorio=False):
    tz = timezone.get_current_timezone()
    documents = DocumentoFiscal.objects.filter(
        ambiente=config.ambiente,
        status__in=[DocumentoFiscal.Status.AUTORIZADA, DocumentoFiscal.Status.CANCELADA],
        created_at__gte=timezone.make_aware(datetime.combine(inicio, time.min), tz),
        created_at__lte=timezone.make_aware(datetime.combine(fim, time.max), tz),
    ).only(
        'id', 'id_externo', 'tipo', 'serie', 'numero', 'chave_acesso',
        'valor_total', 'xml_conteudo',
    ).order_by('created_at', 'id')
    count = missing = 0
    documentos_relatorio = []
    output = io.BytesIO()
    with zipfile.ZipFile(output, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
        for document in documents.iterator(chunk_size=100):
            if not document.xml_conteudo or (
                document.status == DocumentoFiscal.Status.AUTORIZADA
                and not is_processed_authorized_xml(bytes(document.xml_conteudo))
            ):
                missing += 1
                continue
            name = re.sub(r'[^A-Za-z0-9_-]', '', f'{document.tipo}-{document.serie}-{document.numero}')
            # Data fixa torna o mesmo pacote idêntico em uma tentativa de reenvio.
            entry = zipfile.ZipInfo(f'notas/{name}-{document.id_externo}.xml', (1980, 1, 1, 0, 0, 0))
            archive.writestr(entry, bytes(document.xml_conteudo), compress_type=zipfile.ZIP_DEFLATED, compresslevel=6)
            count += 1
            if document.tipo in {DocumentoFiscal.Tipo.NFCE, DocumentoFiscal.Tipo.NFE}:
                xml_bytes = bytes(document.xml_conteudo)
                access_key = access_key_from_xml(xml_bytes) or str(document.chave_acesso or '').strip()
                if not re.fullmatch(r'\d{44}', access_key):
                    raise FiscalError(
                        f'Não foi possível extrair a chave de acesso da {document.tipo} série '
                        f'{document.serie or "—"} nº {document.numero or "—"} do XML armazenado. '
                        'Recupere o XML autorizado antes de gerar o relatório.',
                        http_status=409,
                    )
                documentos_relatorio.append({
                    'tipo': document.tipo,
                    'status': (
                        'TRANSMITIDO'
                        if document.status == DocumentoFiscal.Status.AUTORIZADA
                        else 'CANCELADO'
                    ),
                    'numero': document.numero,
                    'serie': document.serie,
                    'data_emissao': timezone.localtime(document.created_at).date(),
                    'chave_acesso': access_key,
                    'protocolo': document.protocolo,
                    'valor_total': document.valor_total,
                })
            if output.tell() > MAX_ZIP_BYTES:
                raise FiscalValidationError('O ZIP excede 20 MB. Selecione um período menor para enviar.')
        # Inclua protocolos correspondentes às notas do período, mesmo quando
        # a regularização aconteceu em um mês posterior.
        invalidated = filter_period(
            DocumentoFiscal.objects.filter(ambiente=config.ambiente, status=DocumentoFiscal.Status.INUTILIZADA),
            {'data_inicio': inicio.isoformat(), 'data_fim': fim.isoformat()}, 'created_at',
        )
        records = set()
        for doc in invalidated:
            record = InutilizacaoNumeracao.objects.filter(
                ambiente=config.ambiente, tipo=doc.tipo, serie=doc.serie,
                ano=timezone.localtime(doc.created_at).year,
                status=InutilizacaoNumeracao.Status.INUTILIZADA, codigo_status__in=['102', '563', '256'],
                numero_inicial__lte=int(doc.numero), numero_final__gte=int(doc.numero),
            ).order_by('pk').first() if str(doc.numero).isdigit() else None
            if (not record or not FiscalService.inutilizacao_confirmada(record) or not record.xml_conteudo
                    or (record.codigo_status == '256' and not record.protocolo)):
                raise FiscalError('Há numeração inutilizada sem protocolo XML disponível. Regularize antes de enviar.', http_status=409)
            documentos_relatorio.append({
                'tipo': doc.tipo,
                'status': 'INUTILIZADO',
                'numero': doc.numero,
                'serie': doc.serie,
                'data_emissao': timezone.localtime(doc.created_at).date(),
                'chave_acesso': 'CHAVE NÃO GERADA',
                'protocolo': record.protocolo,
                'valor_total': doc.valor_total,
            })
            if record.pk not in records:
                entry = zipfile.ZipInfo(f'inutilizacoes/{record.tipo}-{record.serie}-{record.ano}-{record.numero_inicial}-{record.numero_final}-{record.id_externo}.xml', (1980, 1, 1, 0, 0, 0))
                archive.writestr(entry, bytes(record.xml_conteudo), compress_type=zipfile.ZIP_DEFLATED, compresslevel=6)
                records.add(record.pk)
                count += 1
                if output.tell() > MAX_ZIP_BYTES:
                    raise FiscalValidationError('O ZIP excede 20 MB. Selecione um período menor para enviar.')
    if missing:
        raise FiscalError(
            f'Há {missing} nota(s) do período sem XML autorizado completo. Consulte a SEFAZ e recupere o XML antes do envio.',
            http_status=409,
        )
    if not count:
        raise FiscalValidationError('Nenhuma nota ou inutilização com XML foi encontrada no período e ambiente selecionados.')
    content = output.getvalue()
    if len(content) > MAX_ZIP_BYTES:
        raise FiscalValidationError('O ZIP excede 20 MB. Selecione um período menor para enviar.')
    if incluir_dados_relatorio:
        return content, count, documentos_relatorio
    return content, count


def _validar_documentos_exportaveis(config, inicio, fim):
    unresolved = filter_period(
        DocumentoFiscal.objects.filter(ambiente=config.ambiente),
        {'data_inicio': inicio.isoformat(), 'data_fim': fim.isoformat()}, 'created_at',
    ).exclude(status__in=[
        DocumentoFiscal.Status.AUTORIZADA,
        DocumentoFiscal.Status.CANCELADA,
        DocumentoFiscal.Status.INUTILIZADA,
    ]).order_by('created_at', 'pk')
    blocked = list(unresolved[:10])
    if blocked:
        numbers = ', '.join(
            f'{doc.tipo} série {doc.serie or "—"} nº {doc.numero or "—"}'
            for doc in blocked
        )
        total = unresolved.count()
        raise FiscalError(
            f'Baixa bloqueada: há {total} documento(s) sem situação fiscal confirmada: {numbers}. '
            'Consulte ou regularize esses documentos antes de baixar os arquivos.',
            http_status=409,
        )


def preparar_arquivos_xml_contador(*, data_inicio, data_fim, usuario=None, regularizar=False):
    config = ConfiguracaoFiscal.atual()
    if regularizar:
        verificar_e_regularizar(config, data_inicio, data_fim, usuario)
    else:
        _validar_documentos_exportaveis(config, data_inicio, data_fim)
    xml_zip, count, documentos_relatorio = compactar_xmls(
        config, data_inicio, data_fim, incluir_dados_relatorio=True,
    )
    relatorio_pdf, total_notas = gerar_relatorio_xmls_pdf(
        documentos_relatorio, config, data_inicio, data_fim,
    )
    xml_filename = f'xmls-fiscais-{data_inicio.isoformat()}-a-{data_fim.isoformat()}-{config.ambiente}.zip'
    relatorio_filename = f'relatorio-xmls-fiscais-{data_inicio.isoformat()}-a-{data_fim.isoformat()}.pdf'
    return {
        'config': config,
        'xml_zip': xml_zip,
        'xml_filename': xml_filename,
        'relatorio_pdf': relatorio_pdf,
        'relatorio_filename': relatorio_filename,
        'count': count,
        'quantidade_notas': len(documentos_relatorio),
        'total_notas': total_notas,
    }


def baixar_arquivos_xmls_contador(*, data_inicio, data_fim, usuario=None):
    files = preparar_arquivos_xml_contador(
        data_inicio=data_inicio, data_fim=data_fim, usuario=usuario,
    )
    output = io.BytesIO()
    with zipfile.ZipFile(output, 'w', compression=zipfile.ZIP_DEFLATED) as package:
        with zipfile.ZipFile(io.BytesIO(files['xml_zip']), 'r') as xml_archive:
            for entry in xml_archive.infolist():
                package.writestr(entry, xml_archive.read(entry.filename))
        package.writestr(files['relatorio_filename'], files['relatorio_pdf'])
    if output.tell() > MAX_ZIP_BYTES:
        raise FiscalValidationError('O pacote com relatório excede 20 MB. Selecione um período menor para baixar.')
    return (
        output.getvalue(),
        f'arquivos-fiscais-{data_inicio.isoformat()}-a-{data_fim.isoformat()}-{files["config"].ambiente}.zip',
    )


def enviar_xmls_contador(*, data_inicio, data_fim, email='', usuario=None):
    config = ConfiguracaoFiscal.atual()
    recipient = (email or config.email_contador).strip()
    try:
        validate_email(recipient)
        validate_email(config.email_remetente)
    except ValidationError:
        raise FiscalValidationError('Informe um e-mail válido para o contador e um remetente válido na configuração fiscal.')
    if not settings.RESEND_API_KEY:
        raise FiscalConfigurationError('O envio por e-mail ainda não foi configurado no servidor (Resend).')
    files = preparar_arquivos_xml_contador(
        data_inicio=data_inicio, data_fim=data_fim, usuario=usuario, regularizar=True,
    )
    count = files['count']
    documentos_relatorio_count = files['quantidade_notas']
    filename = files['xml_filename']
    relatorio_pdf = files['relatorio_pdf']
    relatorio_filename = files['relatorio_filename']
    company = (config.nome_fantasia or config.razao_social or 'Bella Fornada').replace('\r', ' ').replace('\n', ' ')
    period = f'{data_inicio:%d/%m/%Y} a {data_fim:%d/%m/%Y}'
    payload = {
        'from': formataddr((company, config.email_remetente)),
        'to': [recipient],
        'subject': f'XMLs fiscais - {company} - {period}',
        'text': f'Seguem em anexo o pacote ZIP com {count} XML(s) fiscais e o relatório PDF com número, série, chave de acesso, valor, quantidade e total das notas de {company}.\nPeríodo de emissão: {period}.\nAmbiente: {config.ambiente}.',
        'attachments': [
            {'filename': filename, 'content': base64.b64encode(files['xml_zip']).decode('ascii'), 'content_type': 'application/zip'},
            {'filename': relatorio_filename, 'content': base64.b64encode(relatorio_pdf).decode('ascii'), 'content_type': 'application/pdf'},
        ],
    }
    fingerprint = hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=True).encode()).hexdigest()
    try:
        response = requests.post(
            'https://api.resend.com/emails',
            headers={'Authorization': f'Bearer {settings.RESEND_API_KEY}', 'Idempotency-Key': f'fiscal-xml/{fingerprint}', 'Content-Type': 'application/json'},
            json=payload, timeout=(5, 30),
        )
    except requests.Timeout:
        raise FiscalError('O serviço demorou para confirmar o envio. Tente novamente; o mesmo pacote não será enviado em duplicidade.', http_status=504)
    except requests.RequestException:
        raise FiscalError('Não foi possível conectar ao serviço de e-mail. Tente novamente.', http_status=503)
    if response.status_code in (401, 403):
        raise FiscalConfigurationError('Confira o token do Resend e a autorização do domínio do remetente.')
    if response.status_code == 429:
        raise FiscalError('O serviço de e-mail atingiu um limite temporário. Aguarde e tente novamente.', http_status=503)
    if not response.ok:
        raise FiscalError('O Resend não aceitou o envio. Confira o remetente e tente novamente.', http_status=502)
    try:
        message_id = response.json()['id']
        if not isinstance(message_id, str) or not message_id:
            raise ValueError('Resposta sem identificador')
    except (ValueError, KeyError, TypeError):
        raise FiscalError('O serviço retornou uma confirmação inválida. Tente novamente.', http_status=502)
    logger.info('Envio de XMLs e relatório aceitos pelo Resend: usuario=%s quantidade=%s id=%s', getattr(usuario, 'pk', None), count, message_id)
    return {
        'email': recipient, 'quantidade': count, 'arquivo': filename,
        'relatorio': relatorio_filename, 'quantidade_notas': documentos_relatorio_count,
        'total_notas': str(files['total_notas']), 'resend_id': message_id,
        'ambiente': config.ambiente,
    }
