from decimal import Decimal

import pytest

from apps.fiscal.models import ConfiguracaoFiscal, DocumentoFiscal
from apps.vendas.tests.factories import UserFactory, VendaFactory, VendaItemFactory


def document(sale, status, environment='producao', suffix=''):
    return DocumentoFiscal.objects.create(
        venda=sale, tipo='NFCE', status=status, ambiente=environment,
        valor_total=Decimal(str(sale.total)) - Decimal(str(sale.desconto)),
        referencia=f'{sale.pk}:{status}:{environment}:{suffix}',
    )


@pytest.mark.django_db
def test_fiscal_totals_scope_environment_no_duplicate_pending_and_net_values(auth_client):
    config = ConfiguracaoFiscal.atual()
    config.ambiente = 'producao'
    config.save()
    authorized = VendaFactory(status='FINALIZADA', total='100.00', desconto='10.00')
    document(authorized, 'AUTORIZADA')
    authorized.total = Decimal('999.00')
    authorized.save(update_fields=['total'])  # O total fiscal preserva o valor emitido.
    pending = VendaFactory(status='FINALIZADA', total='40.00', desconto='5.00')
    VendaItemFactory(venda=pending, quantidade=1, preco_unitario='40.00')
    document(pending, 'REJEITADA')
    document(pending, 'ERRO')
    without_note = VendaFactory(status='FINALIZADA', total='20.00')
    VendaItemFactory(venda=without_note, quantidade=1, preco_unitario='20.00')
    document(without_note, 'AUTORIZADA', environment='homologacao')
    canceled = VendaFactory(status='FINALIZADA', total='30.00')
    VendaItemFactory(venda=canceled, quantidade=1, preco_unitario='30.00')
    document(canceled, 'CANCELADA')
    VendaFactory(status='FINALIZADA', total='500.00')  # Sem itens: não pode emitir.
    VendaFactory(status='CANCELADA', total='800.00')

    response = auth_client.get('/api/fiscal/documentos/totalizadores/')
    assert response.status_code == 200
    assert response.data['ambiente'] == 'producao'
    assert response.data['transmitidas']['quantidade'] == 1
    assert Decimal(response.data['transmitidas']['valor']) == Decimal('90.00')
    assert response.data['pendentes']['quantidade'] == 2
    assert Decimal(response.data['pendentes']['valor']) == Decimal('55.00')


@pytest.mark.django_db
def test_fiscal_totals_respect_operator_and_eligible_sale_filter(api_client, auth_client):
    user = UserFactory()
    own = VendaFactory(status='FINALIZADA', total='12.00', sessao__operador=user)
    VendaItemFactory(venda=own, quantidade=1, preco_unitario='12.00')
    other = VendaFactory(status='FINALIZADA', total='25.00')
    VendaItemFactory(venda=other, quantidade=1, preco_unitario='25.00')
    eligible = auth_client.get('/api/fiscal/documentos/vendas-elegiveis/', {'venda': own.pk})
    assert eligible.data['count'] == 1
    assert eligible.data['results'][0]['id'] == own.pk

    api_client.force_authenticate(user=user)
    response = api_client.get('/api/fiscal/documentos/totalizadores/')
    assert response.status_code == 200
    assert response.data['pendentes']['quantidade'] == 1
    assert Decimal(response.data['pendentes']['valor']) == Decimal('12.00')
    eligible = api_client.get('/api/fiscal/documentos/vendas-elegiveis/', {'venda': other.pk})
    assert eligible.data['count'] == 0


@pytest.mark.django_db
def test_period_filters_documents_and_pending_sales_in_local_time(auth_client):
    from datetime import datetime, timezone

    config = ConfiguracaoFiscal.atual()
    config.ambiente = 'producao'
    config.save()
    # Fortaleza: início de dezembro às 03h UTC; fim às 03h UTC de janeiro.
    times = [
        datetime(2026, 12, 1, 2, 59, 59, tzinfo=timezone.utc),
        datetime(2026, 12, 1, 3, tzinfo=timezone.utc),
        datetime(2027, 1, 1, 2, 59, 59, tzinfo=timezone.utc),
        datetime(2027, 1, 1, 3, tzinfo=timezone.utc),
    ]
    expected = []
    for index, moment in enumerate(times):
        sale = VendaFactory(status='FINALIZADA', total='10.00')
        note = document(sale, 'AUTORIZADA')
        DocumentoFiscal.objects.filter(pk=note.pk).update(created_at=moment)
        pending = VendaFactory(status='FINALIZADA', total='20.00', desconto='2.00')
        VendaItemFactory(venda=pending, quantidade=1, preco_unitario='20.00')
        type(pending).objects.filter(pk=pending.pk).update(data=moment)
        if index in (1, 2):
            expected.append(str(note.pk))
    params = {'data_inicio': '2026-12-01', 'data_fim': '2026-12-31'}
    listing = auth_client.get('/api/fiscal/documentos/', params)
    assert listing.status_code == 200
    assert {str(row['id']) for row in listing.data['results']} == set(expected)
    totals = auth_client.get('/api/fiscal/documentos/totalizadores/', params)
    assert totals.status_code == 200
    assert totals.data['transmitidas']['quantidade'] == 2
    assert Decimal(totals.data['transmitidas']['valor']) == Decimal('20.00')
    assert totals.data['pendentes']['quantidade'] == 2
    assert Decimal(totals.data['pendentes']['valor']) == Decimal('36.00')


@pytest.mark.django_db
@pytest.mark.parametrize('params', [
    {'data_inicio': 'invalida'},
    {'data_fim': '2026-02-30'},
    {'data_inicio': '2026-12-31', 'data_fim': '2026-12-01'},
])
def test_invalid_period_returns_validation_error(auth_client, params):
    for path in ('/api/fiscal/documentos/', '/api/fiscal/documentos/totalizadores/'):
        assert auth_client.get(path, params).status_code == 400
