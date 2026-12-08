import base64
import hashlib
import re
from decimal import Decimal, ROUND_HALF_UP

from django.utils import timezone

from apps.fiscal.crypto import decrypt_secret
from apps.produtos.barcodes import gtin_valido
from apps.produtos.fiscal_codes import NORMAL_ICMS_CST, PIS_COFINS_CST, SIMPLES_CSOSN
from apps.produtos.models import Produto

from .errors import FiscalConfigurationError, FiscalValidationError

CENT = Decimal("0.01")
FOUR = Decimal("0.0001")
TEN = Decimal("0.0000000001")
HOMOLOGATION_ITEM_DESCRIPTION = (
    "NOTA FISCAL EMITIDA EM AMBIENTE DE HOMOLOGACAO - SEM VALOR FISCAL"
)


def only_digits(value):
    return re.sub(r"\D", "", str(value or ""))


def _money(value):
    return Decimal(value or 0).quantize(CENT, rounding=ROUND_HALF_UP)


def access_key_from_payload(config, payload):
    """Build the access key from fields the issuer already fixed before sending."""
    nfe = payload.get("nfe") or {}
    company = nfe.get("empresa") or {}
    municipality_code = only_digits(company.get("codigoMunicipio") or config.codigo_municipio)
    cnpj = only_digits(company.get("cnpj") or config.cnpj)
    emitted_at = str(nfe.get("dataEmissao") or "")[:10]
    try:
        year, month, _day = emitted_at.split("-")
        series = int(company.get("serie") or nfe.get("serie"))
        number = int(nfe.get("numeroNotaEmitir"))
        numeric_code = int(nfe.get("codigoNumerico"))
    except (AttributeError, TypeError, ValueError):
        return ""
    if len(municipality_code) != 7 or len(cnpj) != 14 or not (1 <= series <= 999):
        return ""
    if not (1 <= number <= 999999999) or not (0 <= numeric_code <= 99999999):
        return ""
    model = str(nfe.get("modelo") or "")
    emission_type = str(nfe.get("tipoEmissao") or "1")
    if model not in {"55", "65"} or not emission_type.isdigit() or len(emission_type) != 1:
        return ""
    base = (
        municipality_code[:2] + year[-2:] + month + cnpj + model
        + str(series).zfill(3) + str(number).zfill(9) + emission_type
        + str(numeric_code).zfill(8)
    )
    checksum = sum(int(digit) * weight for digit, weight in zip(reversed(base), (2, 3, 4, 5, 6, 7, 8, 9) * 6))
    remainder = checksum % 11
    check_digit = 0 if remainder < 2 else 11 - remainder
    return f"{base}{check_digit}"


class NFeConsultaPayloadBuilder:
    def __init__(self, configuracao):
        self.config = configuracao

    def build(self, chave):
        if not self.config.api_key_encrypted or not self.config.certificado_encrypted:
            raise FiscalConfigurationError("Configure a chave da Geranet e o certificado A1.")
        chave = only_digits(chave)
        if len(chave) != 44:
            raise FiscalValidationError("O documento não possui chave de acesso válida para consulta.")
        try:
            raw = base64.b64decode(
                decrypt_secret(self.config.certificado_encrypted), validate=True
            )
        except Exception as exc:
            raise FiscalConfigurationError("O certificado A1 armazenado é inválido.") from exc
        return {
            "chave": chave,
            "ambiente": "1" if self.config.ambiente == "producao" else "2",
            "certificadoDigital": raw.hex(),
            "senhaCertificadoDigital": decrypt_secret(
                self.config.certificado_senha_encrypted
            ),
        }


class VendaFiscalPayloadBuilder:
    PAYMENT_CODES = {
        "DINHEIRO": "01", "CARTAO_CREDITO": "03", "CARTAO_DEBITO": "04",
        "FIADO": "05", "PIX": "17",
    }

    def __init__(self, venda, *, tipo, canal, configuracao, numero, serie, referencia):
        self.venda = venda
        self.tipo = tipo
        self.canal = canal
        self.config = configuracao
        self.numero = int(numero)
        self.serie = str(serie)
        self.referencia = referencia

    def build(self):
        self._validate()
        now = timezone.localtime().strftime("%Y-%m-%d %H:%M:%S")
        nfe = {
            "empresa": self._company(),
            "indicadorPresenca": "4" if self.canal == "DELIVERY" else "1",
            "indicativoIntermediador": "0",
            "numeroNotaEmitir": str(self.numero),
            "codigoNumerico": str(int(hashlib.sha256(self.referencia.encode()).hexdigest(), 16) % 100000000).zfill(8),
            "dataSaida": now,
            "dataEmissao": now,
            "modelo": "65" if self.tipo == "NFCE" else "55",
            "ambiente": self._environment(),
            "tipo": "1",
            "frete": "9",
            "finalidade": "1",
            "naturezaOperacao": "Venda de mercadoria",
            "numeroVenda": str(self.venda.pk),
            "pagamento": self._payments(),
            "itens": self._items(),
        }
        recipient = self._recipient(required=self.tipo == "NFE")
        if recipient:
            nfe["cliente"] = recipient
        return {
            "acao": "emitir",
            "modeloDocumento": "nfe",
            "certificadoDigital": self._certificate_hex(),
            "senhaCertificadoDigital": decrypt_secret(self.config.certificado_senha_encrypted),
            "ambiente": self._environment(),
            "modelo": nfe["modelo"],
            "ufEmitente": self.config.uf,
            "nfe": nfe,
        }

    def build_cancellation(self, document, justificativa):
        return {
            "acao": "cancelar", "modeloDocumento": "nfe",
            "chave": document.chave_acesso, "protocolo": document.protocolo,
            "justificativa": justificativa,
            "certificadoDigital": self._certificate_hex(),
            "senhaCertificadoDigital": decrypt_secret(self.config.certificado_senha_encrypted),
            "ambiente": self._environment(),
            "modelo": "65" if document.tipo == "NFCE" else "55",
            "ufEmitente": self.config.uf,
        }

    def build_correction(self, document, *, sequencia, texto_correcao):
        return {
            "acao": "cartaCorrecao",
            "modeloDocumento": "nfe",
            "chave": document.chave_acesso,
            "numeroCorrecao": str(sequencia),
            "textoCorrecao": texto_correcao,
            "certificadoDigital": self._certificate_hex(),
            "senhaCertificadoDigital": decrypt_secret(
                self.config.certificado_senha_encrypted
            ),
            "ambiente": self._environment(),
            "modelo": "55",
            "ufEmitente": self.config.uf,
        }
    def _validate(self):
        if self.venda.status != "FINALIZADA" or not self.venda.itens.exists():
            raise FiscalValidationError("Somente vendas finalizadas e com itens podem emitir nota.")
        required = {
            "CNPJ": self.config.cnpj, "inscrição estadual": self.config.inscricao_estadual,
            "razão social": self.config.razao_social, "logradouro": self.config.logradouro,
            "número": self.config.numero, "bairro": self.config.bairro,
            "município": self.config.municipio, "código IBGE": self.config.codigo_municipio,
            "UF": self.config.uf, "CEP": self.config.cep,
        }
        missing = [label for label, value in required.items() if not str(value or "").strip()]
        if missing:
            raise FiscalConfigurationError("Complete a configuração da empresa: " + ", ".join(missing) + ".")
        if len(only_digits(self.config.cnpj)) != 14 or len(only_digits(self.config.codigo_municipio)) != 7:
            raise FiscalConfigurationError("CNPJ ou código IBGE da empresa inválido.")
        if not self.config.api_key_encrypted or not self.config.certificado_encrypted:
            raise FiscalConfigurationError("Configure a chave da Geranet e o certificado A1.")

    def _environment(self):
        return "1" if self.config.ambiente == "producao" else "2"

    def _certificate_hex(self):
        try:
            raw = base64.b64decode(decrypt_secret(self.config.certificado_encrypted), validate=True)
        except Exception as exc:
            raise FiscalConfigurationError("O certificado A1 armazenado é inválido.") from exc
        return raw.hex()

    def _company(self):
        c = self.config
        return {
            "cnpj": only_digits(c.cnpj), "inscricaoEstadual": c.inscricao_estadual,
            "razaoSocial": c.razao_social, "nomeFantasia": c.nome_fantasia,
            "telefone": only_digits(c.telefone), "email": c.email,
            "logradouro": c.logradouro, "numero": c.numero, "complemento": c.complemento,
            "bairro": c.bairro, "municipio": c.municipio,
            "codigoMunicipio": only_digits(c.codigo_municipio), "uf": c.uf,
            "cep": only_digits(c.cep), "codigoRegimeTributario": c.codigo_regime_tributario,
            "tipoAtividade": c.tipo_atividade, "serie": self.serie, "ibptAutomatico": "sim",
        }

    def _items(self):
        sale_items = list(self.venda.itens.select_related("produto"))
        gross_total = sum((_money(i.subtotal) for i in sale_items), Decimal("0"))
        discount_total = _money(self.venda.desconto)
        freight_total = _money(self.venda.taxa_entrega)
        allocated_discount = allocated_freight = Decimal("0")
        result = []
        for index, item in enumerate(sale_items):
            p = item.produto
            if p.fiscal_confianca not in {
                Produto.ConfiancaFiscal.ALTA,
                Produto.ConfiancaFiscal.MEDIA,
            }:
                raise FiscalValidationError(
                    f"O produto '{p.nome}' ainda não possui revisão fiscal aprovada."
                )
            ncm, cfop = only_digits(p.ncm), only_digits(p.cfop)
            if len(ncm) != 8 or ncm == "00000000":
                raise FiscalValidationError(f"O produto '{p.nome}' precisa de NCM válido.")
            if len(cfop) != 4:
                raise FiscalValidationError(f"O produto '{p.nome}' precisa de CFOP válido.")
            line = _money(item.subtotal)
            if index == len(sale_items) - 1:
                discount, freight = discount_total - allocated_discount, freight_total - allocated_freight
            else:
                discount = (discount_total * line / gross_total).quantize(CENT)
                freight = (freight_total * line / gross_total).quantize(CENT)
                allocated_discount += discount
                allocated_freight += freight
            commercial_gtin = only_digits(p.codigo_barras)
            taxable_gtin = only_digits(getattr(p, "gtin_tributavel", ""))
            gtin_candidate = (
                commercial_gtin if gtin_valido(commercial_gtin) else taxable_gtin
            )
            ean = gtin_candidate if gtin_valido(gtin_candidate) else "SEM GTIN"
            cst = str(p.cst_icms or "").strip()
            regime_simples = self.config.codigo_regime_tributario in {"1", "4"}
            valid_icms_codes = SIMPLES_CSOSN if regime_simples else NORMAL_ICMS_CST
            if cst not in valid_icms_codes:
                label = "CSOSN" if regime_simples else "CST ICMS"
                raise FiscalValidationError(f"O produto '{p.nome}' precisa de {label} válido.")
            pis_cst = str(p.cst_pis or "").strip()
            cofins_cst = str(p.cst_cofins or "").strip()
            if pis_cst not in PIS_COFINS_CST:
                raise FiscalValidationError(f"O produto '{p.nome}' precisa de CST PIS válido.")
            if cofins_cst not in PIS_COFINS_CST:
                raise FiscalValidationError(f"O produto '{p.nome}' precisa de CST COFINS válido.")

            quantidade = Decimal(item.quantidade)
            valor_unitario = Decimal(item.preco_unitario)
            fator = Decimal(getattr(p, "fator_conversao_tributavel", 1) or 1)
            if fator <= 0:
                raise FiscalValidationError(
                    f"O produto '{p.nome}' precisa de fator de conversão tributável válido."
                )
            unidade_comercial = (p.unidade_medida or "UN").upper()[:6]
            unidade_tributavel = (
                getattr(p, "unidade_tributavel", "") or unidade_comercial
            ).upper()[:6]
            fiscal_item = {
                "quantidade": quantidade.quantize(FOUR),
                "valorUnitario": valor_unitario.quantize(FOUR),
                "valorTotal": line, "desconto": discount, "frete": freight,
                "seguro": Decimal("0.00"), "outro": Decimal("0.00"),
                "ncmProduto": ncm, "cest": only_digits(p.cest), "tipoItem": "00",
                "eanProduto": ean, "codigoProduto": str(p.codigo_legado or p.pk),
                "nomeProduto": self._item_description(p, index), "cfop": cfop,
                "unidadeMedidaProduto": unidade_comercial,
                "unidadeTributavel": unidade_tributavel,
                "quantidadeTributavel": (quantidade * fator).quantize(FOUR),
                "valorUnitarioTributavel": (valor_unitario / fator).quantize(TEN),
                "origemProduto": str(p.origem_mercadoria or "0"),
                "pisCst": pis_cst, "pisAliquota": Decimal(p.aliquota_pis or 0),
                "cofinsCst": cofins_cst, "cofinsAliquota": Decimal(p.aliquota_cofins or 0),
            }
            fiscal_item["icmsCsosn" if regime_simples else "icmsCst"] = cst
            if p.codigo_beneficio_fiscal:
                fiscal_item["codigoBeneficioFiscal"] = p.codigo_beneficio_fiscal
            result.append(fiscal_item)
        return result

    def _item_description(self, product, index):
        if self.tipo == "NFCE" and self._environment() == "2" and index == 0:
            return HOMOLOGATION_ITEM_DESCRIPTION
        return product.nome[:120]

    def _payments(self):
        payments = list(self.venda.pagamentos.all())
        if not payments:
            raise FiscalValidationError("A venda não possui forma de pagamento fiscal.")
        details = []
        for payment in payments:
            detail = {
                "tipo": self.PAYMENT_CODES.get(payment.forma, "99"),
                "valor": _money(payment.valor),
                "indicadorPagamento": "1" if payment.forma == "FIADO" else "0",
            }
            # O PDV registra cartão e Pix em terminais externos, sem TEF
            # integrado ao ERP. A SEFAZ exige o grupo de pagamento eletrônico;
            # na Geranet, tipoIntegracao=2 gera esse grupo como não integrado.
            if payment.forma in {"CARTAO_CREDITO", "CARTAO_DEBITO", "PIX"}:
                detail["tipoIntegracao"] = "2"
            details.append(detail)
        paid = sum((item["valor"] for item in details), Decimal("0"))
        return {"troco": max(paid - _money(self.venda.total_liquido), Decimal("0")), "detalhamento": details}

    def _recipient(self, *, required):
        client = self.venda.cliente
        if not client:
            if required:
                raise FiscalValidationError("Selecione um cliente para emitir NF-e.")
            # A Geranet usa estes campos do objeto cliente para preencher o
            # indFinal da NFC-e, mesmo quando o consumidor não informa CPF.
            # Sem o objeto, o motor assume consumidor normal e a SEFAZ rejeita
            # a NFC-e com o cStat 716.
            return {
                "consumidorFinal": "1",
                "indicadorIEdestinatario": "9",
                "inscricaoEstadual": "",
            }
        document = only_digits(client.cpf_cnpj)
        if len(document) not in {11, 14}:
            if required:
                raise FiscalValidationError("O CPF/CNPJ do cliente é inválido.")
            return None
        recipient = {
            "razaoSocial": client.razao_social or client.nome,
            "consumidorFinal": "1", "indicadorIEdestinatario": "1" if client.inscricao_estadual else "9",
            "inscricaoEstadual": client.inscricao_estadual or "",
            "telefone": only_digits(client.telefone), "email": client.email or "",
        }
        recipient["cnpj" if len(document) == 14 else "cpf"] = document
        address = {
            "logradouro": client.endereco, "numero": client.numero,
            "complemento": client.complemento, "bairro": client.bairro,
            "municipio": client.cidade, "codigoMunicipio": only_digits(client.codigo_municipio),
            "uf": (client.uf or "").upper(), "cep": only_digits(client.cep),
            "codigoPais": "1058", "nomePais": "BRASIL",
        }
        if required:
            missing = [key for key in ("logradouro", "numero", "bairro", "municipio", "codigoMunicipio", "uf", "cep") if not address[key]]
            if missing or len(address["codigoMunicipio"]) != 7:
                raise FiscalValidationError("Complete o endereço e o código IBGE do cliente para emitir NF-e.")
        if address["logradouro"]:
            recipient.update(address)
        return recipient


class InutilizacaoFiscalPayloadBuilder:
    def __init__(self, configuracao):
        self.config = configuracao

    def build(self, *, tipo, serie, ano, numero_inicial, numero_final, justificativa):
        if not self.config.api_key_encrypted or not self.config.certificado_encrypted:
            raise FiscalConfigurationError("Configure a chave da Geranet e o certificado A1.")
        try:
            raw = base64.b64decode(
                decrypt_secret(self.config.certificado_encrypted), validate=True
            )
        except Exception as exc:
            raise FiscalConfigurationError("O certificado A1 armazenado é inválido.") from exc
        return {
            "acao": "inutilizarNumeracao",
            "modeloDocumento": "nfe",
            "cnpj": only_digits(self.config.cnpj),
            "serie": str(serie),
            "ano": str(ano),
            "numeroInicial": str(numero_inicial),
            "numeroFinal": str(numero_final),
            "justificativa": justificativa,
            "certificadoDigital": raw.hex(),
            "senhaCertificadoDigital": decrypt_secret(
                self.config.certificado_senha_encrypted
            ),
            "ambiente": "1" if self.config.ambiente == "producao" else "2",
            "modelo": "65" if tipo == "NFCE" else "55",
            "ufEmitente": self.config.uf,
        }
