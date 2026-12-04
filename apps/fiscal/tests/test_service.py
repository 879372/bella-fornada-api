from decimal import Decimal
from datetime import timedelta
from types import SimpleNamespace

import pytest

from apps.fiscal.models import (
    CartaCorrecaoFiscal,
    ConfiguracaoFiscal,
    DocumentoFiscal,
    InutilizacaoNumeracao,
    TentativaFiscal,
)
from apps.fiscal.services.errors import FiscalConflictError
from apps.fiscal.services.errors import GeranetAPIError
from apps.fiscal.services.client import GeranetResponse
from apps.fiscal.services.fiscal import FiscalService
from apps.fiscal.serializers import DocumentoFiscalSerializer
from apps.vendas.tests.factories import VendaFactory
from django.utils import timezone


class SuccessfulClient:
    def __init__(self):
        self.payloads = []

    def emitir(self, payload):
        self.payloads.append(payload)
        return GeranetResponse(
            data={
                "situacao": "sucesso",
                "cstat": "100",
                "mensagem": "Autorizado o uso da NF-e",
                "chave": "1" * 44,
                "protocolo": "123456789",
            },
            status_code=200,
        )


class FakeBuilder:
    calls = []

    def __init__(self, venda, **kwargs):
        self.__class__.calls.append((venda, kwargs))

    def build(self):
        return {"acao": "emitir"}


@pytest.mark.django_db
@pytest.mark.parametrize('status', ['REJEITADA', 'INDEFINIDO', 'ERRO'])
def test_reenvia_documento_rejeitado_com_mesmo_numero(monkeypatch, admin_user, status):
    config = ConfiguracaoFiscal.atual()
    config.proximo_numero_nfce = 8
    config.save()
    venda = VendaFactory(status="FINALIZADA", total=Decimal("10.00"))
    document = DocumentoFiscal.objects.create(
        venda=venda,
        tipo="NFCE",
        status=status,
        ambiente="homologacao",
        referencia=f"venda:{venda.id_externo}:nfce",
        numero="7",
        serie="2",
        codigo_status="878",
        mensagem_sefaz="URL de consulta inválida",
    )
    client = SuccessfulClient()
    FakeBuilder.calls = []
    monkeypatch.setattr("apps.fiscal.services.fiscal.VendaFiscalPayloadBuilder", FakeBuilder)

    result, created = FiscalService(client=client).emitir(
        venda=venda,
        tipo="NFCE",
        usuario=admin_user,
    )

    config.refresh_from_db()
    assert created is False
    assert result.pk == document.pk
    assert result.status == DocumentoFiscal.Status.AUTORIZADA
    assert result.numero == "7"
    assert config.proximo_numero_nfce == 8
    assert FakeBuilder.calls[0][1]["numero"] == "7"
    assert FakeBuilder.calls[0][1]["serie"] == "2"
    assert FakeBuilder.calls[0][1]["referencia"] == document.referencia
    assert len(client.payloads) == 1
    assert TentativaFiscal.objects.filter(documento=document).count() == 1


@pytest.mark.django_db
def test_documento_autorizado_continua_idempotente(monkeypatch):
    venda = VendaFactory(status="FINALIZADA", total="10.00")
    document = DocumentoFiscal.objects.create(
        venda=venda,
        tipo="NFE",
        status="AUTORIZADA",
        ambiente="homologacao",
        referencia=f"venda:{venda.id_externo}:nfe",
        numero="3",
        serie="2",
    )
    client = SimpleNamespace(emitir=lambda payload: pytest.fail("não deveria transmitir"))
    monkeypatch.setattr(
        "apps.fiscal.services.fiscal.VendaFiscalPayloadBuilder",
        lambda *args, **kwargs: pytest.fail("não deveria reconstruir o payload"),
    )

    result, created = FiscalService(client=client).emitir(venda=venda, tipo="NFE")

    assert created is False
    assert result.pk == document.pk


@pytest.mark.django_db
def test_nao_reenvia_rejeitada_em_ambiente_diferente(monkeypatch):
    config = ConfiguracaoFiscal.atual()
    config.ambiente = "producao"
    config.save()
    venda = VendaFactory(status="FINALIZADA", total="10.00")
    DocumentoFiscal.objects.create(
        venda=venda,
        tipo="NFCE",
        status="REJEITADA",
        ambiente="homologacao",
        referencia=f"venda:{venda.id_externo}:nfce",
        numero="1",
        serie="2",
    )
    monkeypatch.setattr(
        "apps.fiscal.services.fiscal.VendaFiscalPayloadBuilder",
        lambda *args, **kwargs: pytest.fail("não deveria construir o payload"),
    )

    with pytest.raises(FiscalConflictError, match="outro ambiente fiscal"):
        FiscalService(client=SimpleNamespace()).emitir(venda=venda, tipo="NFCE")


@pytest.mark.django_db
def test_inutiliza_faixa_e_registra_retorno(monkeypatch, admin_user):
    config = ConfiguracaoFiscal.atual()
    config.ambiente = "homologacao"
    config.save()
    document = DocumentoFiscal.objects.create(
        tipo='NFCE', status='REJEITADA', ambiente='homologacao',
        referencia='nova-inutilizacao', numero='3', serie='2',
    )
    monkeypatch.setattr(
        "apps.fiscal.services.fiscal.InutilizacaoFiscalPayloadBuilder.build",
        lambda *args, **kwargs: {"acao": "inutilizarNumeracao"},
    )
    client = SimpleNamespace(
        inutilizar_numeracao=lambda payload: GeranetResponse(
            data={
                "situacao": "sucesso",
                "cstat": "102",
                "mensagem": "Inutilização de número homologado",
                "protocolo": "123456789",
            },
            status_code=200,
        )
    )

    record = FiscalService(client=client).inutilizar_numeracao(
        tipo="NFCE",
        serie="2",
        ano=2026,
        numero_inicial=3,
        numero_final=4,
        justificativa="Numeração não utilizada no sistema.",
        usuario=admin_user,
    )

    assert record.status == InutilizacaoNumeracao.Status.INUTILIZADA
    assert record.codigo_status == "102"
    assert record.ambiente == "homologacao"
    assert record.solicitada_por == admin_user
    document.refresh_from_db()
    assert document.status == 'INUTILIZADA'
    assert document.eventos.get().status_novo == 'INUTILIZADA'


@pytest.mark.django_db
def test_nao_inutiliza_numero_autorizado():
    config = ConfiguracaoFiscal.atual()
    config.ambiente = "producao"
    config.save()
    venda = VendaFactory(status="FINALIZADA", total="10.00")
    DocumentoFiscal.objects.create(
        venda=venda,
        tipo="NFCE",
        status="AUTORIZADA",
        ambiente="producao",
        referencia=f"venda:{venda.id_externo}:nfce",
        numero="2",
        serie="2",
    )

    with pytest.raises(FiscalConflictError, match="número autorizado"):
        FiscalService(client=SimpleNamespace()).inutilizar_numeracao(
            tipo="NFCE",
            serie="2",
            ano=2026,
            numero_inicial=1,
            numero_final=3,
            justificativa="Numeração não utilizada no sistema.",
        )


@pytest.mark.django_db
def test_timeout_de_emissao_marca_resultado_indefinido(monkeypatch):
    venda = VendaFactory(status="FINALIZADA", total=Decimal("10.00"))
    FakeBuilder.calls = []
    monkeypatch.setattr("apps.fiscal.services.fiscal.VendaFiscalPayloadBuilder", FakeBuilder)
    client = SimpleNamespace(
        emitir=lambda payload: (_ for _ in ()).throw(
            GeranetAPIError(
                "Tempo limite excedido.",
                code="geranet_timeout",
                http_status=504,
            )
        )
    )

    with pytest.raises(GeranetAPIError):
        FiscalService(client=client).emitir(venda=venda, tipo="NFCE")

    document = DocumentoFiscal.all_objects.get(venda=venda, tipo="NFCE")
    assert document.status == DocumentoFiscal.Status.INDEFINIDO
    assert "Tempo limite" in document.mensagem_sefaz


@pytest.mark.django_db
def test_timeout_retornado_no_corpo_nao_e_marcado_como_rejeicao(monkeypatch):
    venda = VendaFactory(status="FINALIZADA", total=Decimal("10.00"))
    FakeBuilder.calls = []
    monkeypatch.setattr("apps.fiscal.services.fiscal.VendaFiscalPayloadBuilder", FakeBuilder)
    client = SimpleNamespace(
        emitir=lambda payload: GeranetResponse(
            data={
                "situacao": "erro",
                "mensagem": "Erro Interno: 110 Erro HTTP: 0 Connection timed out",
            },
            status_code=200,
        )
    )

    document, created = FiscalService(client=client).emitir(
        venda=venda,
        tipo="NFCE",
    )

    assert created is True
    assert document.status == DocumentoFiscal.Status.INDEFINIDO
    assert DocumentoFiscalSerializer(document).data["pode_inutilizar"] is False


@pytest.mark.django_db
def test_reprocessa_resultado_indefinido_com_mesmo_numero(monkeypatch, admin_user):
    venda = VendaFactory(status="FINALIZADA", total=Decimal("10.00"))
    document = DocumentoFiscal.objects.create(
        venda=venda,
        tipo="NFCE",
        status="INDEFINIDO",
        ambiente="homologacao",
        referencia=f"venda:{venda.id_externo}:nfce",
        numero="21",
        serie="1",
        mensagem_sefaz="Connection timed out",
    )
    FakeBuilder.calls = []
    monkeypatch.setattr("apps.fiscal.services.fiscal.VendaFiscalPayloadBuilder", FakeBuilder)

    result, created = FiscalService(client=SuccessfulClient()).emitir(
        venda=venda,
        tipo="NFCE",
        usuario=admin_user,
    )

    assert created is False
    assert result.pk == document.pk
    assert result.status == DocumentoFiscal.Status.AUTORIZADA
    assert result.numero == "21"
    assert FakeBuilder.calls[0][1]["numero"] == "21"


@pytest.mark.django_db
def test_inutilizacao_bloqueia_numero_com_resultado_indefinido():
    config = ConfiguracaoFiscal.atual()
    config.ambiente = "producao"
    config.save()
    venda = VendaFactory(status="FINALIZADA", total="10.00")
    DocumentoFiscal.objects.create(
        venda=venda,
        tipo="NFCE",
        status="INDEFINIDO",
        ambiente="producao",
        referencia=f"venda:{venda.id_externo}:nfce",
        numero="22",
        serie="1",
        mensagem_sefaz="Connection timed out",
    )

    with pytest.raises(FiscalConflictError, match="ainda não confirmado"):
        FiscalService(client=SimpleNamespace()).inutilizar_numeracao(
            tipo="NFCE",
            serie="1",
            ano=2026,
            numero_inicial=22,
            numero_final=22,
            justificativa="Numeração não utilizada no sistema.",
        )


@pytest.mark.django_db
def test_rejeicao_definitiva_pode_ser_preparada_para_inutilizacao():
    venda = VendaFactory(status="FINALIZADA", total=Decimal("10.00"))
    document = DocumentoFiscal.objects.create(
        venda=venda,
        tipo="NFE",
        status="REJEITADA",
        ambiente="homologacao",
        referencia=f"venda:{venda.id_externo}:nfe",
        numero="23",
        serie="1",
        codigo_status="225",
        mensagem_sefaz="Falha no schema XML",
    )

    data = DocumentoFiscalSerializer(document).data

    assert data["pode_inutilizar"] is True
    assert "rejeitada definitivamente" in data["motivo_inutilizacao"].lower()


class CorrectionBuilder:
    def __init__(self, *args, **kwargs):
        pass

    def build_correction(self, document, **kwargs):
        return {"acao": "cartaCorrecao", **kwargs}


@pytest.mark.django_db
def test_registra_carta_correcao_da_nfe(monkeypatch, admin_user):
    ConfiguracaoFiscal.atual()
    venda = VendaFactory(status="FINALIZADA", total="10.00")
    document = DocumentoFiscal.objects.create(
        venda=venda,
        tipo="NFE",
        status="AUTORIZADA",
        ambiente="homologacao",
        referencia=f"venda:{venda.id_externo}:nfe",
        numero="1",
        serie="2",
        chave_acesso="1" * 44,
    )
    monkeypatch.setattr(
        "apps.fiscal.services.fiscal.VendaFiscalPayloadBuilder",
        CorrectionBuilder,
    )
    client = SimpleNamespace(
        carta_correcao=lambda payload: GeranetResponse(
            data={
                "situacao": "sucesso",
                "cstat": "135",
                "mensagem": "Evento registrado e vinculado a NF-e",
                "protocolo": "123456789",
            },
            status_code=200,
        )
    )

    record = FiscalService(client=client).carta_correcao(
        document,
        texto_correcao="Correção da informação complementar da nota.",
        usuario=admin_user,
    )

    assert record.status == CartaCorrecaoFiscal.Status.REGISTRADA
    assert record.sequencia == 1
    assert record.protocolo == "123456789"


@pytest.mark.django_db
@pytest.mark.parametrize("tipo,permitido", [("NFCE", True), ("NFE", False)])
def test_cancelamento_fora_do_prazo_do_rn(tipo, permitido):
    config = ConfiguracaoFiscal.atual()
    config.uf = "RN"
    config.save()
    venda = VendaFactory(status="FINALIZADA", total=Decimal("10.00"))
    document = DocumentoFiscal.objects.create(
        venda=venda,
        tipo=tipo,
        status="AUTORIZADA",
        ambiente="homologacao",
        referencia=f"venda:{venda.id_externo}:nfce",
        numero="1",
        serie="2",
        chave_acesso="1" * 44,
        protocolo="123",
        autorizada_em=timezone.now() - timedelta(days=1, minutes=1),
    )

    can_cancel, _deadline, reason = FiscalService.cancellation_state(document, config)

    assert can_cancel is permitido
    if permitido:
        assert "Geranet" in reason
        assert "30 minutos" in reason
        assert DocumentoFiscalSerializer(document).data["pode_cancelar"] is True
    else:
        assert "24 horas" in reason


@pytest.mark.django_db
@pytest.mark.parametrize("aceito", [True, False])
def test_envia_cancelamento_nfce_expirada_e_respeita_retorno(monkeypatch, aceito):
    config = ConfiguracaoFiscal.atual()
    config.uf = "RN"
    config.save()
    venda = VendaFactory(status="FINALIZADA", total=Decimal("10.00"))
    document = DocumentoFiscal.objects.create(
        venda=venda, tipo="NFCE", status="AUTORIZADA", ambiente=config.ambiente,
        referencia=f"venda:{venda.id_externo}:nfce", numero="1", serie="2",
        chave_acesso="1" * 44, protocolo="123", codigo_status="100",
        autorizada_em=timezone.now() - timedelta(days=1),
    )
    payload = {"acao": "cancelar", "chave": document.chave_acesso, "modelo": "65"}
    monkeypatch.setattr(
        "apps.fiscal.services.fiscal.VendaFiscalPayloadBuilder.build_cancellation",
        lambda self, doc, reason: payload,
    )
    enviados = []

    def cancelar(data):
        enviados.append(data)
        return GeranetResponse(data={
            "situacao": "sucesso" if aceito else "erro",
            "cstat": "135" if aceito else "501",
            "mensagem": "Evento registrado" if aceito else "Prazo de cancelamento excedido",
        }, status_code=200)

    service = FiscalService(client=SimpleNamespace(cancelar=cancelar))
    if aceito:
        service.cancelar(document, "Destinatário não identificado na emissão.")
    else:
        with pytest.raises(GeranetAPIError, match="Prazo de cancelamento excedido"):
            service.cancelar(document, "Destinatário não identificado na emissão.")
    document.refresh_from_db()
    assert enviados == [payload]
    assert document.status == ("CANCELADA" if aceito else "AUTORIZADA")
    attempt = document.tentativas.get()
    assert attempt.resultado == ("SUCESSO" if aceito else "ERRO")




@pytest.mark.django_db
def test_inutilizacao_confirmada_concilia_documento_e_nao_retransmite():
    config = ConfiguracaoFiscal.atual()
    document = DocumentoFiscal.objects.create(
        tipo='NFCE', status='REJEITADA', ambiente=config.ambiente,
        referencia='inutilizacao-confirmada', numero='123', serie='1',
    )
    record = InutilizacaoNumeracao.objects.create(
        tipo='NFCE', ambiente=config.ambiente, serie='1',
        ano=timezone.localtime(document.created_at).year,
        numero_inicial=123, numero_final=123, justificativa='Numeracao nao utilizada.',
        status='INUTILIZADA', codigo_status='102',
    )
    service = FiscalService(client=SimpleNamespace())
    returned = service.inutilizar_numeracao(
        tipo='NFCE', serie='1', ano=record.ano, numero_inicial=123,
        numero_final=123, justificativa='Numeracao nao utilizada.',
    )
    document.refresh_from_db()
    assert returned.pk == record.pk
    assert document.status == 'INUTILIZADA'
    assert document.eventos.get().status_anterior == 'REJEITADA'
    assert DocumentoFiscalSerializer(document).data['status_display'] == 'Numeração inutilizada'
    assert DocumentoFiscalSerializer(document).data['pode_inutilizar'] is False
    assert service.aplicar_inutilizacao(record) == 0
    assert document.eventos.count() == 1


@pytest.mark.django_db
def test_conciliacao_nao_altera_autorizada_ou_outro_ano():
    config = ConfiguracaoFiscal.atual()
    authorized = DocumentoFiscal.objects.create(
        tipo='NFCE', status='AUTORIZADA', ambiente=config.ambiente,
        referencia='inutilizacao-autorizada', numero='123', serie='1',
    )
    rejected = DocumentoFiscal.objects.create(
        tipo='NFCE', status='REJEITADA', ambiente=config.ambiente,
        referencia='inutilizacao-outro-ano', numero='124', serie='1',
    )
    record = InutilizacaoNumeracao.objects.create(
        tipo='NFCE', ambiente=config.ambiente, serie='1',
        ano=timezone.localtime(authorized.created_at).year,
        numero_inicial=123, numero_final=124, justificativa='Numeracao nao utilizada.',
        status='INUTILIZADA', codigo_status='102',
    )
    DocumentoFiscal.objects.filter(pk=rejected.pk).update(created_at=rejected.created_at.replace(year=record.ano - 1))
    assert FiscalService.aplicar_inutilizacao(record) == 0
    authorized.refresh_from_db()
    rejected.refresh_from_db()
    assert authorized.status == 'AUTORIZADA'
    assert rejected.status == 'REJEITADA'


@pytest.mark.django_db
@pytest.mark.parametrize('code,message', [('100', 'DigestValue nao confere'), ('', 'Erro HTTP: 503')])
@pytest.mark.parametrize('confirmed', [True, False])
def test_solicita_inutilizacao_de_rejeitada_sem_reemitir_e_aguarda_sefaz(monkeypatch, code, message, confirmed):
    config = ConfiguracaoFiscal.atual()
    config.ambiente = 'producao'
    config.save()
    document = DocumentoFiscal.objects.create(
        tipo='NFCE', status='REJEITADA', ambiente=config.ambiente,
        referencia='inutilizacao-ambigua', numero='123', serie='1',
        codigo_status=code, mensagem_sefaz=message,
    )
    assert DocumentoFiscalSerializer(document).data['pode_inutilizar'] is True
    monkeypatch.setattr('apps.fiscal.services.fiscal.InutilizacaoFiscalPayloadBuilder.build',
                        lambda *args, **kwargs: {'acao': 'inutilizarNumeracao'})
    calls = []
    def invalidate(payload):
        calls.append(payload)
        return GeranetResponse({'situacao': 'sucesso' if confirmed else 'erro',
            'cstat': '102' if confirmed else '241', 'mensagem': 'Retorno da SEFAZ'}, 200)
    record = FiscalService(client=SimpleNamespace(inutilizar_numeracao=invalidate)).inutilizar_numeracao(
        tipo='NFCE', serie='1', ano=timezone.localtime(document.created_at).year,
        numero_inicial=123, numero_final=123, justificativa='Numeracao nao utilizada.',
        allow_uncertain_rejection=True,
    )
    document.refresh_from_db()
    assert calls == [{'acao': 'inutilizarNumeracao'}]
    assert record.status == ('INUTILIZADA' if confirmed else 'REJEITADA')
    assert document.status == ('INUTILIZADA' if confirmed else 'REJEITADA')


@pytest.mark.django_db
@pytest.mark.parametrize('code,protocol,end,confirmed', [
    ('563', '123456789012345', 123, True), ('563', '', 123, False),
    ('256', '', 123, True), ('256', '', 124, False), ('241', '123456789012345', 123, False),
])
def test_ja_inutilizado_concilia_somente_faixa_identificada(monkeypatch, code, protocol, end, confirmed):
    config = ConfiguracaoFiscal.atual()
    doc = DocumentoFiscal.objects.create(tipo='NFCE', status='REJEITADA', ambiente=config.ambiente,
        referencia='duplicidade-inutilizacao', numero='123', serie='1')
    monkeypatch.setattr('apps.fiscal.services.fiscal.InutilizacaoFiscalPayloadBuilder.build', lambda self, **kwargs: kwargs)
    calls = []
    def invalidate(payload):
        calls.append(payload)
        return GeranetResponse({'situacao': 'erro', 'cstat': code, 'protocolo': protocol, 'mensagem': 'Já existe pedido de inutilização'}, 200)
    service = FiscalService(client=SimpleNamespace(inutilizar_numeracao=invalidate))
    kwargs = dict(tipo='NFCE', serie='1', ano=timezone.localtime(doc.created_at).year,
        numero_inicial=123, numero_final=end, justificativa='Numeracao nao utilizada.')
    record = service.inutilizar_numeracao(**kwargs)
    doc.refresh_from_db()
    assert (doc.status == 'INUTILIZADA') == confirmed
    assert record.codigo_status == code
    if confirmed:
        assert doc.mensagem_sefaz == 'Numeração inutilizada na SEFAZ.'
        assert DocumentoFiscalSerializer(doc).data['pode_inutilizar'] is False
        assert service.inutilizar_numeracao(**kwargs).pk == record.pk
        assert len(calls) == 1


@pytest.mark.django_db
def test_recupera_duplicidade_salva_sem_retransmitir():
    config = ConfiguracaoFiscal.atual()
    doc = DocumentoFiscal.objects.create(tipo='NFCE', status='REJEITADA', ambiente=config.ambiente,
        referencia='duplicado-historico', numero='123', serie='1')
    record = InutilizacaoNumeracao.objects.create(tipo='NFCE', ambiente=config.ambiente, serie='1',
        ano=timezone.localtime(doc.created_at).year, numero_inicial=123, numero_final=123,
        justificativa='Numeracao nao utilizada.', status='REJEITADA', codigo_status='563', protocolo='123456789012345')
    result = FiscalService(client=SimpleNamespace()).inutilizar_numeracao(tipo='NFCE', serie='1', ano=record.ano,
        numero_inicial=123, numero_final=123, justificativa='Numeracao nao utilizada.')
    doc.refresh_from_db()
    assert result.status == doc.status == 'INUTILIZADA'
    assert result.pk == record.pk


@pytest.mark.django_db
def test_autorizacao_preserva_chave_e_protocolo_para_cancelamento():
    venda = VendaFactory(status="FINALIZADA", total=Decimal("10.00"))
    document = DocumentoFiscal.objects.create(
        venda=venda, tipo="NFCE", status="PROCESSANDO", ambiente="homologacao",
        referencia=f"venda:{venda.id_externo}:nfce", numero="1", serie="1",
    )
    FiscalService()._apply_response(document, {
        "situacao": "sucesso", "cstat": "100", "chave": "1" * 44,
        "protocolo": "123456789012345", "mensagem": "Autorizado",
    }, 200, cancellation=False)
    document.refresh_from_db()
    assert document.chave_acesso == "1" * 44
    assert document.protocolo == "123456789012345"
    FiscalService()._apply_response(document, {
        "situacao": "sucesso", "cstat": "135", "protocolo": "987654321012345",
        "mensagem": "Evento registrado",
    }, 200, cancellation=True)
    document.refresh_from_db()
    assert document.chave_acesso == "1" * 44
    assert document.protocolo == "987654321012345"
    assert document.status == "CANCELADA"
