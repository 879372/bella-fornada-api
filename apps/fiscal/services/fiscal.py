import binascii
import logging
import re
from datetime import datetime, timedelta

from django.db import IntegrityError, transaction
from django.db.models import Max
from django.utils import timezone

from apps.fiscal.models import (
    ConfiguracaoFiscal,
    CartaCorrecaoFiscal,
    DocumentoFiscal,
    EventoFiscal,
    InutilizacaoNumeracao,
    TentativaFiscal,
)

from .client import FiscalBinaryResponse, GeranetClient
from .errors import FiscalConflictError, FiscalValidationError, GeranetAPIError
from .payloads import (
    InutilizacaoFiscalPayloadBuilder,
    NFeConsultaPayloadBuilder,
    VendaFiscalPayloadBuilder,
    access_key_from_payload,
)
from .security import extract_safe_error, sanitize_text
from .xml import (
    access_key_from_xml,
    authorization_details,
    authorized_xml_from_response,
    decode_hex_xml,
    is_processed_authorized_xml,
)

logger = logging.getLogger(__name__)
REFERENCE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,99}$")
MAX_DOCUMENT_BYTES = 20 * 1024 * 1024
AMBIGUOUS_RESPONSE_MARKERS = (
    "connection timed out",
    "erro http: 0",
    "tempo limite",
    "timeout",
    "timed out",
    "curl error 28",
    "http: 503",
    "http error 503",
)


class FiscalService:
    @staticmethod
    def inutilizacao_confirmada(record):
        if record.codigo_status == '102':
            return record.status == InutilizacaoNumeracao.Status.INUTILIZADA
        if record.codigo_status == '563':
            return str(record.protocolo).isdigit() and len(record.protocolo) == 15
        # 256 numa faixa informa apenas sobreposição; num único número,
        # identifica exatamente a numeração já inutilizada.
        return record.codigo_status == '256' and record.numero_inicial == record.numero_final

    def __init__(self, *, client=None):
        self._client = client

    @staticmethod
    def default_reference(venda, tipo):
        return f"venda:{venda.id_externo}:{tipo.lower()}"

    @staticmethod
    def normalize_reference(reference):
        reference = str(reference or "").strip()
        if not REFERENCE_RE.fullmatch(reference):
            raise FiscalValidationError("A referência fiscal informada é inválida.")
        return reference

    def _client_for(self, config):
        return self._client or GeranetClient(config)

    @staticmethod
    def _is_ambiguous_error(error):
        return getattr(error, "code", "") in {
            "geranet_timeout",
            "geranet_indisponivel",
        } or (getattr(error, "upstream_status", 0) or 0) >= 500

    @staticmethod
    def _is_ambiguous_message(message):
        normalized = str(message or "").lower()
        return any(marker in normalized for marker in AMBIGUOUS_RESPONSE_MARKERS)

    @classmethod
    def _is_ambiguous_response(cls, data, http_status):
        message = " ".join(
            str(data.get(field, ""))
            for field in ("mensagem", "message", "erro", "error")
        )
        return int(http_status or 0) >= 500 or cls._is_ambiguous_message(message)

    @classmethod
    def invalidation_state(cls, document, *, allow_uncertain_rejection=False):
        if document.status == DocumentoFiscal.Status.INUTILIZADA:
            return False, "Esta numeração já foi inutilizada na SEFAZ."
        if document.codigo_status == "100":
            return False, "Há indicação de autorização. Confira o documento na SEFAZ antes de inutilizar."
        if not str(document.numero or "").isdigit() or not str(document.serie or "").isdigit():
            return False, "O documento não possui número e série válidos para inutilização."
        if document.status == DocumentoFiscal.Status.INDEFINIDO or (
            cls._is_ambiguous_message(document.mensagem_sefaz) and not allow_uncertain_rejection
        ):
            return (
                False,
                "O resultado da transmissão ainda é incerto. Reprocesse antes de inutilizar.",
            )
        if document.status != DocumentoFiscal.Status.REJEITADA:
            return False, "Somente numeração com rejeição definitiva pode ser inutilizada."
        if document.codigo_status == "100" or cls._is_ambiguous_message(document.mensagem_sefaz):
            return True, "Solicite a inutilização sem reenviar a nota. A SEFAZ precisa confirmar se a numeração está disponível."
        return True, "Numeração rejeitada definitivamente e disponível para inutilização."

    def emitir(self, *, venda, tipo, usuario=None, canal=DocumentoFiscal.Canal.PDV,
               pedido_delivery_id=None, referencia=None):
        tipo = str(tipo).upper()
        if tipo not in DocumentoFiscal.Tipo.values:
            raise FiscalValidationError("Tipo de documento fiscal inválido.")
        reference = self.normalize_reference(referencia or self.default_reference(venda, tipo))
        existing = DocumentoFiscal.all_objects.filter(referencia=reference).first()
        if existing:
            if existing.venda_id != venda.pk or existing.tipo != tipo:
                raise FiscalConflictError("A referência fiscal já está em uso.")
            if existing.status in {
                DocumentoFiscal.Status.REJEITADA,
                DocumentoFiscal.Status.INDEFINIDO,
                DocumentoFiscal.Status.ERRO,
            }:
                return self._retry_document(existing, venda=venda, usuario=usuario)
            return existing, False

        try:
            with transaction.atomic():
                config = ConfiguracaoFiscal.objects.select_for_update().get(pk=ConfiguracaoFiscal.atual().pk)
                number_field = "proximo_numero_nfce" if tipo == "NFCE" else "proximo_numero_nfe"
                series_field = "serie_nfce" if tipo == "NFCE" else "serie_nfe"
                number, series = getattr(config, number_field), getattr(config, series_field)
                builder = VendaFiscalPayloadBuilder(
                    venda, tipo=tipo, canal=canal, configuracao=config,
                    numero=number, serie=series, referencia=reference,
                )
                payload = builder.build()
                document = DocumentoFiscal.objects.create(
                    venda=venda, pedido_delivery_id=pedido_delivery_id, canal=canal,
                    tipo=tipo, status=DocumentoFiscal.Status.PROCESSANDO,
                    ambiente=config.ambiente, referencia=reference,
                    valor_total=venda.total_liquido, numero=str(number), serie=series,
                    chave_acesso=access_key_from_payload(config, payload),
                    solicitada_por=usuario if getattr(usuario, "is_authenticated", False) else None,
                )
                setattr(config, number_field, number + 1)
                config.save(update_fields=[number_field, "updated_at"])
                EventoFiscal.objects.create(
                    documento=document, tipo=EventoFiscal.Tipo.EMISSAO_SOLICITADA,
                    status_anterior=DocumentoFiscal.Status.PENDENTE,
                    status_novo=DocumentoFiscal.Status.PROCESSANDO,
                    descricao="Emissão fiscal solicitada à Geranet.",
                )
                attempt = TentativaFiscal.objects.create(documento=document, operacao=TentativaFiscal.Operacao.EMISSAO)
        except IntegrityError:
            existing = DocumentoFiscal.all_objects.filter(referencia=reference).first()
            if existing:
                return existing, False
            raise

        try:
            response = self._client_for(config).emitir(payload)
        except GeranetAPIError as exc:
            self._finish_error(document, attempt, exc, mark_document_error=True)
            document.refresh_from_db()
            if self._needs_consultation(document):
                document = self._consult_after_emission(document, config=config, usuario=usuario)
                if document.status == DocumentoFiscal.Status.AUTORIZADA:
                    return document, True
            raise
        document = self._apply_response(document, response.data, response.status_code, cancellation=False)
        self._finish_success(attempt, response)
        if self._needs_consultation(document):
            document = self._consult_after_emission(document, config=config, usuario=usuario)
        return document, True

    def _retry_document(self, document, *, venda, usuario=None):
        if self._needs_consultation(document):
            key = document.chave_acesso
            if not key and document.xml_conteudo:
                key = access_key_from_xml(bytes(document.xml_conteudo))
            if not key:
                raise FiscalConflictError(
                    "A situação fiscal ainda é incerta e não há chave salva para consultar. Não reenvie este documento."
                )
            document.chave_acesso = key
            document = self.consultar_situacao(document, usuario=usuario)
            if document.status == DocumentoFiscal.Status.AUTORIZADA:
                return document, False
            if self._needs_consultation(document):
                raise FiscalConflictError(
                    "A consulta à SEFAZ ainda não confirmou a situação do documento. O reenvio foi bloqueado; consulte novamente mais tarde."
                )
        with transaction.atomic():
            document = DocumentoFiscal.all_objects.select_for_update().get(pk=document.pk)
            if document.status not in {
                DocumentoFiscal.Status.REJEITADA,
                DocumentoFiscal.Status.INDEFINIDO,
                DocumentoFiscal.Status.ERRO,
            }:
                return document, False

            config = ConfiguracaoFiscal.objects.select_for_update().get(
                pk=ConfiguracaoFiscal.atual().pk
            )
            if document.ambiente != config.ambiente:
                raise FiscalConflictError(
                    "O documento foi emitido em outro ambiente fiscal. "
                    "Altere a configuração para o ambiente original antes de reenviar."
                )
            builder = VendaFiscalPayloadBuilder(
                venda,
                tipo=document.tipo,
                canal=document.canal,
                configuracao=config,
                numero=document.numero,
                serie=document.serie,
                referencia=document.referencia,
            )
            payload = builder.build()
            candidate_key = access_key_from_payload(config, payload)
            old_status = document.status
            document.status = DocumentoFiscal.Status.PROCESSANDO
            document.codigo_status = ""
            document.mensagem_sefaz = ""
            if candidate_key:
                document.chave_acesso = candidate_key
            if getattr(usuario, "is_authenticated", False):
                document.solicitada_por = usuario
            document.save(
                update_fields=[
                    "status",
                    "codigo_status",
                    "mensagem_sefaz",
                    "chave_acesso",
                    "solicitada_por",
                    "updated_at",
                ]
            )
            EventoFiscal.objects.create(
                documento=document,
                tipo=EventoFiscal.Tipo.EMISSAO_SOLICITADA,
                status_anterior=old_status,
                status_novo=DocumentoFiscal.Status.PROCESSANDO,
                descricao=(
                    "Reprocessamento de documento com resultado indefinido solicitado à Geranet."
                    if old_status in {DocumentoFiscal.Status.INDEFINIDO, DocumentoFiscal.Status.ERRO}
                    else "Reenvio de documento rejeitado solicitado à Geranet."
                ),
            )
            attempt = TentativaFiscal.objects.create(
                documento=document,
                operacao=TentativaFiscal.Operacao.EMISSAO,
            )

        try:
            response = self._client_for(config).emitir(payload)
        except GeranetAPIError as exc:
            self._finish_error(document, attempt, exc, mark_document_error=True)
            document.refresh_from_db()
            if self._needs_consultation(document):
                document = self._consult_after_emission(document, config=config, usuario=usuario)
                if document.status == DocumentoFiscal.Status.AUTORIZADA:
                    return document, False
            raise
        document = self._apply_response(
            document,
            response.data,
            response.status_code,
            cancellation=False,
        )
        self._finish_success(attempt, response)
        if self._needs_consultation(document):
            document = self._consult_after_emission(document, config=config, usuario=usuario)
        return document, False

    @classmethod
    def _needs_consultation(cls, document):
        if document.status in {
            DocumentoFiscal.Status.AUTORIZADA,
            DocumentoFiscal.Status.CANCELADA,
            DocumentoFiscal.Status.INUTILIZADA,
        }:
            return False
        return (
            document.status in {DocumentoFiscal.Status.INDEFINIDO, DocumentoFiscal.Status.ERRO}
            or document.codigo_status == "100"
            or cls._is_ambiguous_message(document.mensagem_sefaz)
        )

    def _consult_after_emission(self, document, *, config, usuario=None):
        if not document.chave_acesso:
            return document
        try:
            return self.consultar_situacao(document, usuario=usuario, config=config)
        except Exception as exc:
            logger.warning(
                "Consulta automática da SEFAZ não concluiu: documento=%s erro=%s",
                document.pk,
                sanitize_text(exc, max_length=200),
            )
            document.refresh_from_db()
            return document

    @staticmethod
    def _parse_authorization_time(value):
        value = str(value or "").strip()
        if not value:
            return None
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        if timezone.is_naive(parsed):
            parsed = timezone.make_aware(parsed)
        return parsed

    def consultar_situacao(self, document, *, usuario=None, config=None):
        config = config or ConfiguracaoFiscal.atual()
        if document.ambiente != config.ambiente:
            raise FiscalConflictError(
                "O documento pertence a outro ambiente fiscal. Altere a configuração para o ambiente original antes de consultar."
            )
        key = str(document.chave_acesso or "").strip()
        if not key and document.xml_conteudo:
            key = access_key_from_xml(bytes(document.xml_conteudo))
        if not key:
            raise FiscalConflictError(
                "Não há chave de acesso salva para consultar este documento."
            )
        payload = NFeConsultaPayloadBuilder(config).build(key)
        client = self._client_for(config)
        consultar = getattr(client, "consultar", None)
        if not callable(consultar):
            raise FiscalConflictError("O cliente fiscal não oferece consulta por chave de acesso.")
        attempt = TentativaFiscal.objects.create(
            documento=document,
            operacao=TentativaFiscal.Operacao.SINCRONIZACAO,
        )
        try:
            response = consultar(payload)
        except GeranetAPIError as exc:
            self._finish_error(document, attempt, exc, mark_document_error=False)
            raise

        data = response.data
        returned_xml = decode_hex_xml(data.get("xmlRetorno"))
        details = authorization_details(returned_xml)
        response_key = str(data.get("chave") or details.get("chave") or "").strip()
        protocol = str(data.get("protocolo") or details.get("protocolo") or "").strip()
        code = str(data.get("cstat") or details.get("codigo_status") or "").strip()
        message = sanitize_text(data.get("mensagem") or details.get("mensagem") or "Consulta concluída.", max_length=500)
        remote_succeeded = str(data.get("situacao", "")).lower() == "sucesso"
        authorized = (
            remote_succeeded
            and code == "100"
            and response_key == key
            and protocol.isdigit()
            and len(protocol) == 15
        )
        now = timezone.now()
        TentativaFiscal.objects.filter(pk=attempt.pk).update(
            resultado=(TentativaFiscal.Resultado.SUCESSO if response.status_code < 500 else TentativaFiscal.Resultado.ERRO),
            http_status=response.status_code,
            status_remoto=sanitize_text(data.get("situacao", ""), max_length=30),
            codigo_erro="" if authorized else sanitize_text(code or "consulta_sem_confirmacao", max_length=50),
            mensagem=message,
            finalizada_em=now,
        )

        with transaction.atomic():
            locked = DocumentoFiscal.all_objects.select_for_update().get(pk=document.pk)
            old_status = locked.status
            locked.ultima_sincronizacao_em = now
            if not locked.chave_acesso:
                locked.chave_acesso = key
            if authorized:
                full_xml = authorized_xml_from_response(
                    data.get("xml"), data.get("xmlRetorno"),
                    bytes(locked.xml_conteudo) if locked.xml_conteudo else b"", key,
                )
                locked.status = DocumentoFiscal.Status.AUTORIZADA
                locked.chave_acesso = key
                locked.protocolo = protocol
                locked.codigo_status = "100"
                locked.mensagem_sefaz = message
                locked.autorizada_em = (
                    self._parse_authorization_time(
                        data.get("dataAutorizacao") or data.get("dhRecbto") or details.get("data_autorizacao")
                    )
                    or locked.autorizada_em
                )
                if full_xml:
                    locked.xml_conteudo = full_xml
                locked.save(update_fields=[
                    "status", "chave_acesso", "protocolo", "codigo_status", "mensagem_sefaz",
                    "autorizada_em", "ultima_sincronizacao_em", "xml_conteudo", "updated_at",
                ])
            elif code == "217":
                locked.status = DocumentoFiscal.Status.REJEITADA
                locked.codigo_status = code
                locked.mensagem_sefaz = message
                locked.protocolo = ""
                locked.save(update_fields=[
                    "status", "codigo_status", "mensagem_sefaz", "protocolo",
                    "chave_acesso", "ultima_sincronizacao_em", "updated_at",
                ])
            else:
                locked.save(update_fields=["chave_acesso", "ultima_sincronizacao_em", "updated_at"])
            if old_status != locked.status:
                description = (
                    "Autorização confirmada pela consulta à SEFAZ."
                    if locked.status == DocumentoFiscal.Status.AUTORIZADA
                    else "Consulta à SEFAZ não localizou o documento."
                )
                EventoFiscal.objects.create(
                    documento=locked, tipo=EventoFiscal.Tipo.STATUS_ALTERADO,
                    status_anterior=old_status, status_novo=locked.status,
                    descricao=description,
                )
            return locked

    def sincronizar(self, document, *, usuario=None):
        return self.consultar_situacao(document, usuario=usuario)

    @staticmethod
    def cancellation_state(document, config=None):
        if document.status != DocumentoFiscal.Status.AUTORIZADA:
            return False, None, "Somente documentos autorizados podem ser cancelados."
        config = config or ConfiguracaoFiscal.atual()
        if not document.autorizada_em or config.uf.upper() != "RN":
            return True, None, "A SEFAZ validará o prazo de cancelamento."
        limit = (
            document.autorizada_em + timedelta(minutes=30)
            if document.tipo == DocumentoFiscal.Tipo.NFCE
            else document.autorizada_em + timedelta(hours=24)
        )
        if timezone.now() > limit:
            label = "30 minutos" if document.tipo == DocumentoFiscal.Tipo.NFCE else "24 horas"
            if document.tipo == DocumentoFiscal.Tipo.NFCE:
                return True, limit, (
                    "O prazo normal de cancelamento no RN (30 minutos) expirou. "
                    "A solicitação será enviada à Geranet e depende de aceitação da SEFAZ."
                )
            return False, limit, f"O prazo normal de cancelamento no RN ({label}) expirou."
        return True, limit, "Documento dentro do prazo normal de cancelamento."

    def cancelar(self, document, justificativa):
        justificativa = sanitize_text(justificativa, max_length=255)
        if len(justificativa) < 15:
            raise FiscalValidationError("A justificativa deve ter no mínimo 15 caracteres.")
        can_cancel, _deadline, reason = self.cancellation_state(document)
        if not can_cancel:
            raise FiscalConflictError(reason)
        if not document.chave_acesso or not document.protocolo:
            raise FiscalConflictError("O documento não possui chave e protocolo para cancelamento.")
        config = ConfiguracaoFiscal.atual()
        builder = VendaFiscalPayloadBuilder(
            document.venda, tipo=document.tipo, canal=document.canal, configuracao=config,
            numero=document.numero, serie=document.serie, referencia=document.referencia,
        )
        payload = builder.build_cancellation(document, justificativa)
        EventoFiscal.objects.create(
            documento=document, tipo=EventoFiscal.Tipo.CANCELAMENTO_SOLICITADO,
            status_anterior=document.status, status_novo=document.status,
            descricao="Cancelamento fiscal solicitado à Geranet.",
        )
        attempt = TentativaFiscal.objects.create(documento=document, operacao=TentativaFiscal.Operacao.CANCELAMENTO)
        try:
            response = self._client_for(config).cancelar(payload)
        except GeranetAPIError as exc:
            self._finish_error(
                document,
                attempt,
                exc,
                mark_document_error=self._is_ambiguous_error(exc),
            )
            raise
        if str(response.data.get("situacao", "")).lower() != "sucesso" or str(response.data.get("cstat", "")) != "135":
            error = GeranetAPIError(extract_safe_error(response.data, fallback="A Geranet não confirmou o cancelamento."))
            self._finish_error(document, attempt, error, mark_document_error=False)
            raise error
        document = self._apply_response(document, response.data, response.status_code, cancellation=True)
        self._finish_success(attempt, response)
        return document

    def inutilizar_numeracao(
        self,
        *,
        tipo,
        serie,
        ano,
        numero_inicial,
        numero_final,
        justificativa,
        usuario=None,
        allow_uncertain_rejection=False,
    ):
        tipo = str(tipo).upper()
        serie = str(serie).strip()
        justificativa = sanitize_text(justificativa, max_length=255)
        if tipo not in DocumentoFiscal.Tipo.values:
            raise FiscalValidationError("Tipo de documento fiscal inválido.")
        if not serie.isdigit() or not 1 <= int(serie) <= 999:
            raise FiscalValidationError("A série deve ser um número entre 1 e 999.")
        serie = str(int(serie))
        if not 2000 <= int(ano) <= 2099:
            raise FiscalValidationError("Informe o ano completo entre 2000 e 2099.")
        if numero_inicial < 1 or numero_final < numero_inicial:
            raise FiscalValidationError("A faixa de numeração é inválida.")
        if len(justificativa) < 15:
            raise FiscalValidationError("A justificativa deve ter no mínimo 15 caracteres.")

        config = ConfiguracaoFiscal.atual()
        documents = DocumentoFiscal.all_objects.filter(
            tipo=tipo,
            ambiente=config.ambiente,
            serie=serie,
            status__in=[
                DocumentoFiscal.Status.AUTORIZADA,
                DocumentoFiscal.Status.CANCELADA,
            ],
        ).values_list("numero", flat=True)
        conflicts = sorted(
            int(number)
            for number in documents
            if str(number).isdigit() and numero_inicial <= int(number) <= numero_final
        )
        if conflicts:
            raise FiscalConflictError(
                "A faixa contém número autorizado ou cancelado no sistema: "
                + ", ".join(str(number) for number in conflicts[:10])
                + "."
            )

        previous = InutilizacaoNumeracao.objects.filter(
            tipo=tipo, ambiente=config.ambiente, serie=serie, ano=ano,
            codigo_status__in=['102', '563', '256'],
            numero_inicial__lte=numero_inicial, numero_final__gte=numero_final,
        )
        for confirmed in previous:
            if self.inutilizacao_confirmada(confirmed):
                if confirmed.status != InutilizacaoNumeracao.Status.INUTILIZADA:
                    confirmed.status = InutilizacaoNumeracao.Status.INUTILIZADA
                    confirmed.save(update_fields=['status', 'updated_at'])
                self.aplicar_inutilizacao(confirmed)
                return confirmed

        unresolved_documents = DocumentoFiscal.all_objects.filter(
            tipo=tipo,
            ambiente=config.ambiente,
            serie=serie,
            status__in=[
                DocumentoFiscal.Status.PENDENTE,
                DocumentoFiscal.Status.PROCESSANDO,
                DocumentoFiscal.Status.INDEFINIDO,
                DocumentoFiscal.Status.ERRO,
                DocumentoFiscal.Status.REJEITADA,
            ],
        ).only("numero", "status", "mensagem_sefaz", "codigo_status")
        unresolved_numbers = sorted(
            int(document.numero)
            for document in unresolved_documents
            if str(document.numero).isdigit()
            and numero_inicial <= int(document.numero) <= numero_final
            # Para rejeitadas, solicita apenas a inutilização; nunca reemite.
            # A resposta da SEFAZ determina se a numeração pode ser inutilizada.
            and (
                document.status != DocumentoFiscal.Status.REJEITADA
                or document.codigo_status == "100"
                or (not allow_uncertain_rejection and self._is_ambiguous_message(document.mensagem_sefaz))
            )
        )
        if unresolved_numbers:
            raise FiscalConflictError(
                "A faixa contém número com resultado fiscal ainda não confirmado: "
                + ", ".join(str(number) for number in unresolved_numbers[:10])
                + ". Reprocesse o documento antes de inutilizar."
            )

        overlapping = InutilizacaoNumeracao.objects.filter(
            tipo=tipo,
            ambiente=config.ambiente,
            serie=serie,
            ano=ano,
            status__in=[
                InutilizacaoNumeracao.Status.PROCESSANDO,
                InutilizacaoNumeracao.Status.INUTILIZADA,
            ],
            numero_inicial__lte=numero_final,
            numero_final__gte=numero_inicial,
        ).exists()
        if overlapping:
            raise FiscalConflictError("A faixa informada já foi inutilizada ou está em processamento.")

        payload = InutilizacaoFiscalPayloadBuilder(config).build(
            tipo=tipo,
            serie=serie,
            ano=ano,
            numero_inicial=numero_inicial,
            numero_final=numero_final,
            justificativa=justificativa,
        )
        record = InutilizacaoNumeracao.objects.create(
            tipo=tipo,
            ambiente=config.ambiente,
            serie=serie,
            ano=ano,
            numero_inicial=numero_inicial,
            numero_final=numero_final,
            justificativa=justificativa,
            solicitada_por=usuario if getattr(usuario, "is_authenticated", False) else None,
        )
        try:
            response = self._client_for(config).inutilizar_numeracao(payload)
        except GeranetAPIError as exc:
            record.status = (
                InutilizacaoNumeracao.Status.INDEFINIDA
                if self._is_ambiguous_error(exc)
                else InutilizacaoNumeracao.Status.ERRO
            )
            record.mensagem_sefaz = sanitize_text(exc.message, max_length=500)
            record.save(update_fields=["status", "mensagem_sefaz", "updated_at"])
            raise

        data = response.data
        successful = (
            str(data.get("situacao", "")).lower() == "sucesso"
            and str(data.get("cstat", "")) == "102"
        )
        record.status = (
            InutilizacaoNumeracao.Status.INUTILIZADA
            if successful
            else InutilizacaoNumeracao.Status.REJEITADA
        )
        record.codigo_status = self._safe(data.get("cstat"), 20)
        record.mensagem_sefaz = sanitize_text(data.get("mensagem", ""), max_length=500)
        protocol = str(data.get("protocolo") or '').strip()
        record.protocolo = protocol if protocol.isdigit() and len(protocol) <= 50 else ''
        if self.inutilizacao_confirmada(record):
            successful = True
            record.status = InutilizacaoNumeracao.Status.INUTILIZADA
        try:
            record.xml_conteudo = self._decode_hex(data.get("xml"), "XML")
        except GeranetAPIError as exc:
            record.status = InutilizacaoNumeracao.Status.ERRO
            record.mensagem_sefaz = sanitize_text(exc.message, max_length=500)
            record.save(update_fields=["status", "mensagem_sefaz", "updated_at"])
            raise
        record.save()
        if successful:
            self.aplicar_inutilizacao(record)
        elif record.codigo_status == "241":
            self._mark_used_numbers_uncertain(record)
        return record

    @staticmethod
    def _mark_used_numbers_uncertain(record):
        with transaction.atomic():
            documents = DocumentoFiscal.all_objects.select_for_update().filter(
                tipo=record.tipo, ambiente=record.ambiente, serie=record.serie,
                created_at__year=record.ano,
            ).exclude(status__in=[
                DocumentoFiscal.Status.AUTORIZADA,
                DocumentoFiscal.Status.CANCELADA,
                DocumentoFiscal.Status.INUTILIZADA,
            ])
            for document in documents:
                if not str(document.numero).isdigit() or not (
                    record.numero_inicial <= int(document.numero) <= record.numero_final
                ):
                    continue
                old_status = document.status
                document.status = DocumentoFiscal.Status.INDEFINIDO
                document.codigo_status = "241"
                document.mensagem_sefaz = (
                    "A SEFAZ informou que a numeração já foi utilizada. "
                    "Consulte a chave de acesso antes de qualquer novo envio."
                )
                document.save(update_fields=[
                    "status", "codigo_status", "mensagem_sefaz", "updated_at",
                ])
                if old_status != document.status:
                    EventoFiscal.objects.create(
                        documento=document, tipo=EventoFiscal.Tipo.STATUS_ALTERADO,
                        status_anterior=old_status, status_novo=document.status,
                        descricao="SEFAZ informou que a numeração já foi utilizada; consulta fiscal necessária.",
                    )

    @staticmethod
    def aplicar_inutilizacao(record):
        """Concilia o histórico com retorno fiscal que identifica a faixa."""
        if record.status != InutilizacaoNumeracao.Status.INUTILIZADA or not FiscalService.inutilizacao_confirmada(record):
            return 0
        changed = 0
        with transaction.atomic():
            documents = DocumentoFiscal.all_objects.select_for_update().filter(
                tipo=record.tipo, ambiente=record.ambiente, serie=record.serie,
                created_at__year=record.ano,
            ).exclude(status__in=[
                DocumentoFiscal.Status.AUTORIZADA, DocumentoFiscal.Status.CANCELADA,
                DocumentoFiscal.Status.INUTILIZADA,
            ])
            for document in documents:
                if not document.numero.isdigit() or not record.numero_inicial <= int(document.numero) <= record.numero_final:
                    continue
                old_status = document.status
                document.status = DocumentoFiscal.Status.INUTILIZADA
                document.mensagem_sefaz = 'Numeração inutilizada na SEFAZ.'
                document.save(update_fields=["status", "mensagem_sefaz", "updated_at"])
                EventoFiscal.objects.create(
                    documento=document, tipo=EventoFiscal.Tipo.STATUS_ALTERADO,
                    status_anterior=old_status, status_novo=document.status,
                    descricao=f"Numeração inutilizada na SEFAZ. Registro de inutilização {record.pk}, retorno {record.codigo_status}.",
                )
                changed += 1
        return changed

    def carta_correcao(self, document, *, texto_correcao, usuario=None):
        texto_correcao = sanitize_text(texto_correcao, max_length=1000)
        if document.tipo != DocumentoFiscal.Tipo.NFE:
            raise FiscalValidationError("Carta de correção está disponível somente para NF-e.")
        if document.status != DocumentoFiscal.Status.AUTORIZADA:
            raise FiscalConflictError("Somente NF-e autorizada pode receber carta de correção.")
        if len(texto_correcao) < 15:
            raise FiscalValidationError("O texto da correção deve ter no mínimo 15 caracteres.")
        if not document.chave_acesso:
            raise FiscalConflictError("A NF-e não possui chave de acesso para carta de correção.")

        with transaction.atomic():
            locked_document = DocumentoFiscal.all_objects.select_for_update().get(
                pk=document.pk
            )
            config = ConfiguracaoFiscal.objects.select_for_update().get(
                pk=ConfiguracaoFiscal.atual().pk
            )
            if locked_document.ambiente != config.ambiente:
                raise FiscalConflictError(
                    "A NF-e pertence a outro ambiente fiscal. Altere a configuração "
                    "para o ambiente original antes de emitir a carta de correção."
                )
            last_sequence = (
                CartaCorrecaoFiscal.all_objects.filter(documento=locked_document)
                .aggregate(value=Max("sequencia"))["value"]
                or 0
            )
            sequence = last_sequence + 1
            builder = VendaFiscalPayloadBuilder(
                locked_document.venda,
                tipo=locked_document.tipo,
                canal=locked_document.canal,
                configuracao=config,
                numero=locked_document.numero,
                serie=locked_document.serie,
                referencia=locked_document.referencia,
            )
            payload = builder.build_correction(
                locked_document,
                sequencia=sequence,
                texto_correcao=texto_correcao,
            )
            record = CartaCorrecaoFiscal.objects.create(
                documento=locked_document,
                sequencia=sequence,
                texto_correcao=texto_correcao,
                solicitada_por=(
                    usuario if getattr(usuario, "is_authenticated", False) else None
                ),
            )

        try:
            response = self._client_for(config).carta_correcao(payload)
        except GeranetAPIError as exc:
            record.status = (
                CartaCorrecaoFiscal.Status.INDEFINIDA
                if self._is_ambiguous_error(exc)
                else CartaCorrecaoFiscal.Status.ERRO
            )
            record.mensagem_sefaz = sanitize_text(exc.message, max_length=500)
            record.save(update_fields=["status", "mensagem_sefaz", "updated_at"])
            raise

        data = response.data
        successful = (
            str(data.get("situacao", "")).lower() == "sucesso"
            and str(data.get("cstat", "")) == "135"
        )
        record.status = (
            CartaCorrecaoFiscal.Status.REGISTRADA
            if successful
            else CartaCorrecaoFiscal.Status.REJEITADA
        )
        record.codigo_status = self._safe(data.get("cstat"), 20)
        record.mensagem_sefaz = sanitize_text(data.get("mensagem", ""), max_length=500)
        record.protocolo = self._safe(data.get("protocolo"), 50)
        try:
            record.xml_conteudo = self._decode_hex(data.get("xml"), "XML")
        except GeranetAPIError as exc:
            record.status = CartaCorrecaoFiscal.Status.ERRO
            record.mensagem_sefaz = sanitize_text(exc.message, max_length=500)
            record.save(update_fields=["status", "mensagem_sefaz", "updated_at"])
            raise
        record.save()
        return record

    def baixar_xml(self, document):
        if not document.xml_conteudo:
            raise FiscalConflictError("O XML ainda não está disponível.")
        if (
            document.status == DocumentoFiscal.Status.AUTORIZADA
            and not is_processed_authorized_xml(bytes(document.xml_conteudo))
        ):
            raise FiscalConflictError("O XML autorizado completo ainda não foi recuperado da SEFAZ.")
        return FiscalBinaryResponse(bytes(document.xml_conteudo), "application/xml")

    def baixar_pdf(self, document):
        if not document.pdf_conteudo:
            raise FiscalConflictError("O PDF ainda não está disponível.")
        return FiscalBinaryResponse(bytes(document.pdf_conteudo), "application/pdf")

    @staticmethod
    def _decode_hex(value, label):
        value = str(value or "").strip()
        if not value:
            return None
        if len(value) > MAX_DOCUMENT_BYTES * 2:
            raise GeranetAPIError(f"O {label} retornado excede o limite permitido.")
        try:
            return binascii.unhexlify(value)
        except (binascii.Error, ValueError) as exc:
            raise GeranetAPIError(f"A Geranet retornou {label} inválido.") from exc

    def _apply_response(self, document, data, http_status, *, cancellation):
        success_code = "135" if cancellation else "100"
        successful = str(data.get("situacao", "")).lower() == "sucesso" and str(data.get("cstat", "")) == success_code
        if successful:
            new_status = (
                DocumentoFiscal.Status.CANCELADA
                if cancellation
                else DocumentoFiscal.Status.AUTORIZADA
            )
        elif self._is_ambiguous_response(data, http_status):
            new_status = DocumentoFiscal.Status.INDEFINIDO
        else:
            new_status = DocumentoFiscal.Status.REJEITADA
        xml_value = data.get("xml") or data.get("xmlTentativa")
        xml, pdf = self._decode_hex(xml_value, "XML"), self._decode_hex(data.get("pdf"), "PDF")
        response_key = self._safe(data.get("chave"), 44)
        if not response_key and xml:
            response_key = access_key_from_xml(xml)
        now = timezone.now()
        with transaction.atomic():
            locked = DocumentoFiscal.all_objects.select_for_update().get(pk=document.pk)
            old_status = locked.status
            locked.status = new_status
            locked.chave_acesso = response_key or locked.chave_acesso
            locked.protocolo = self._safe(data.get("protocolo"), 50) or locked.protocolo
            locked.numero = self._safe(data.get("numero"), 20) or locked.numero
            locked.codigo_status = self._safe(data.get("cstat"), 20)
            locked.mensagem_sefaz = sanitize_text(data.get("mensagem", ""), max_length=500)
            if xml is not None:
                locked.xml_conteudo = xml
            if pdf is not None:
                locked.pdf_conteudo = pdf
            if new_status == DocumentoFiscal.Status.AUTORIZADA:
                locked.autorizada_em = locked.autorizada_em or now
            if new_status == DocumentoFiscal.Status.CANCELADA:
                locked.cancelada_em = locked.cancelada_em or now
            locked.save()
            if old_status != new_status:
                EventoFiscal.objects.create(
                    documento=locked, tipo=EventoFiscal.Tipo.STATUS_ALTERADO,
                    status_anterior=old_status, status_novo=new_status,
                    descricao="Status atualizado pela resposta da Geranet.",
                )
        return locked

    @staticmethod
    def _safe(value, length):
        value = str(value or "").strip()
        # Identificadores fiscais precisam ser preservados para eventos posteriores.
        if value.isascii() and value.isdigit():
            return value[:length]
        return sanitize_text(value, max_length=length)

    @staticmethod
    def _finish_success(attempt, response):
        TentativaFiscal.objects.filter(pk=attempt.pk).update(
            resultado=TentativaFiscal.Resultado.SUCESSO, http_status=response.status_code,
            status_remoto=sanitize_text(response.data.get("situacao", ""), max_length=30),
            finalizada_em=timezone.now(),
        )

    @staticmethod
    def _finish_error(document, attempt, error, *, mark_document_error):
        message = sanitize_text(getattr(error, "message", str(error)), max_length=500)
        TentativaFiscal.objects.filter(pk=attempt.pk).update(
            resultado=TentativaFiscal.Resultado.ERRO,
            http_status=getattr(error, "upstream_status", None),
            codigo_erro=sanitize_text(getattr(error, "code", "fiscal_error"), max_length=50),
            mensagem=message, finalizada_em=timezone.now(),
        )
        if mark_document_error:
            status = (
                DocumentoFiscal.Status.INDEFINIDO
                if FiscalService._is_ambiguous_error(error)
                else DocumentoFiscal.Status.ERRO
            )
            with transaction.atomic():
                locked = DocumentoFiscal.all_objects.select_for_update().get(pk=document.pk)
                old_status = locked.status
                locked.status = status
                locked.mensagem_sefaz = message
                locked.save(update_fields=["status", "mensagem_sefaz", "updated_at"])
                if old_status != status:
                    EventoFiscal.objects.create(
                        documento=locked,
                        tipo=EventoFiscal.Tipo.STATUS_ALTERADO,
                        status_anterior=old_status,
                        status_novo=status,
                        descricao=(
                            "Resultado fiscal indefinido por falha de comunicação."
                            if status == DocumentoFiscal.Status.INDEFINIDO
                            else "Falha na integração fiscal."
                        ),
                    )
