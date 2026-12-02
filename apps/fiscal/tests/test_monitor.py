import pytest

from apps.fiscal.models import ConfiguracaoFiscal, DocumentoFiscal
from apps.fiscal.services.monitor import FiscalMonitorService
from apps.vendas.tests.factories import VendaFactory


@pytest.mark.django_db
def test_monitor_destaca_resultado_indefinido_e_certificado_ausente():
    config = ConfiguracaoFiscal.atual()
    config.ambiente = "homologacao"
    config.save()
    venda = VendaFactory(status="FINALIZADA", total="10.00")
    DocumentoFiscal.objects.create(
        venda=venda,
        tipo="NFCE",
        status="INDEFINIDO",
        ambiente="homologacao",
        referencia=f"venda:{venda.id_externo}:nfce",
        numero="1",
        serie="2",
    )

    result = FiscalMonitorService.build()

    assert result["resumo"]["indefinidas"] == 1
    alert_codes = {alert["codigo"] for alert in result["alertas"]}
    assert "RESULTADO_INDEFINIDO" in alert_codes
    assert "CERTIFICADO_INVALIDO" in alert_codes
    assert result["contingencia"]["suportada"] is False


@pytest.mark.django_db
def test_monitor_filters_month_and_local_day_boundaries(auth_client):
    from datetime import datetime, timezone

    config = ConfiguracaoFiscal.atual()
    config.ambiente = 'producao'
    config.save()
    moments = [
        datetime(2026, 12, 1, 2, 59, 59, tzinfo=timezone.utc),
        datetime(2026, 12, 1, 3, tzinfo=timezone.utc),
        datetime(2027, 1, 1, 2, 59, 59, tzinfo=timezone.utc),
        datetime(2027, 1, 1, 3, tzinfo=timezone.utc),
    ]
    for index, moment in enumerate(moments):
        for status in ['AUTORIZADA', 'REJEITADA', 'INDEFINIDO', 'ERRO', 'PROCESSANDO']:
            sale = VendaFactory(status='FINALIZADA')
            note = DocumentoFiscal.objects.create(
                venda=sale, tipo='NFCE', ambiente='producao', status=status,
                referencia=f'monitor:{index}:{status}',
            )
            DocumentoFiscal.objects.filter(pk=note.pk).update(
                created_at=moment, updated_at=datetime(2020, 1, 1, tzinfo=timezone.utc),
            )
        sale = VendaFactory(status='FINALIZADA')
        type(sale).objects.filter(pk=sale.pk).update(data=moment)
    # Uma nota emitida fora do período ainda comprova que a venda tem documento.
    covered_sale = VendaFactory(status='FINALIZADA')
    type(covered_sale).objects.filter(pk=covered_sale.pk).update(data=moments[1])
    covered_note = DocumentoFiscal.objects.create(
        venda=covered_sale, tipo='NFCE', ambiente='producao', status='AUTORIZADA', referencia='monitor:covered',
    )
    DocumentoFiscal.objects.filter(pk=covered_note.pk).update(created_at=moments[3])
    response = auth_client.get('/api/fiscal/monitor/', {'data_inicio': '2026-12-01', 'data_fim': '2026-12-31'})
    assert response.status_code == 200
    summary = response.data['resumo']
    for key in ['autorizadas', 'rejeitadas', 'indefinidas', 'erros', 'processando_atrasadas', 'vendas_sem_documento']:
        assert summary[key] == 2, key
    for alert in response.data['alertas']:
        if alert['codigo'] in ['RESULTADO_INDEFINIDO', 'DOCUMENTO_REJEITADO', 'ERRO_FISCAL', 'PROCESSAMENTO_ATRASADO', 'VENDAS_SEM_DOCUMENTO']:
            assert alert['quantidade'] == 2
    assert response.data['certificado'] == FiscalMonitorService.build()['certificado']
    unfiltered = auth_client.get('/api/fiscal/monitor/')
    assert unfiltered.data['resumo']['autorizadas'] == 5


@pytest.mark.django_db
@pytest.mark.parametrize('params', [
    {'data_inicio': 'invalida'},
    {'data_fim': '2026-02-30'},
    {'data_inicio': '2026-12-31', 'data_fim': '2026-12-01'},
])
def test_monitor_validates_period(auth_client, params):
    assert auth_client.get('/api/fiscal/monitor/', params).status_code == 400
