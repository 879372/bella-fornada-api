import re
import xml.etree.ElementTree as ET


NFE_NAMESPACE = "http://www.portalfiscal.inf.br/nfe"
MAX_XML_BYTES = 20 * 1024 * 1024


def decode_hex_xml(value):
    value = str(value or "").strip()
    if not value or len(value) > MAX_XML_BYTES * 2 or len(value) % 2:
        return b""
    try:
        return bytes.fromhex(value)
    except ValueError:
        return b""


def local_name(element):
    return element.tag.rsplit("}", 1)[-1]


def find_first(root, name):
    return next((element for element in root.iter() if local_name(element) == name), None)


def parse_xml(content):
    if not content or len(content) > MAX_XML_BYTES:
        return None
    try:
        return ET.fromstring(content)
    except (ET.ParseError, ValueError):
        return None


def access_key_from_xml(content):
    root = parse_xml(content)
    if root is not None:
        inf_nfe = find_first(root, "infNFe")
        identifier = inf_nfe.attrib.get("Id", "") if inf_nfe is not None else ""
        match = re.fullmatch(r"NFe(\d{44})", identifier)
        if match:
            return match.group(1)
        key_element = find_first(root, "chNFe")
        key = (key_element.text or "").strip() if key_element is not None else ""
        if re.fullmatch(r"\d{44}", key):
            return key
    text = content.decode("utf-8", "ignore") if content else ""
    match = re.search(r"\bId=[\"']NFe(\d{44})[\"']", text)
    return match.group(1) if match else ""


def authorization_details(*xml_documents):
    for content in xml_documents:
        root = parse_xml(content)
        if root is None:
            continue
        info = find_first(root, "infProt")
        if info is None:
            continue
        def value(name):
            element = find_first(info, name)
            return (element.text or "").strip() if element is not None else ""
        return {
            "chave": value("chNFe"),
            "protocolo": value("nProt"),
            "codigo_status": value("cStat"),
            "mensagem": value("xMotivo"),
            "data_autorizacao": value("dhRecbto") or value("dhRegEvento"),
            "digest": value("digVal"),
        }
    return {}


def authorized_xml_from_response(xml_value, xml_retorno_value, source_xml, expected_key):
    """Return an official nfeProc only when its SEFAZ protocol matches the signed source."""
    response_xml = decode_hex_xml(xml_value)
    response_root = parse_xml(response_xml)
    if response_root is not None and local_name(response_root) == "nfeProc":
        info = find_first(response_root, "infNFe")
        identifier = info.attrib.get("Id", "") if info is not None else ""
        protocol = find_first(response_root, "protNFe")
        protocol_info = find_first(protocol, "infProt") if protocol is not None else None
        details = authorization_details(ET.tostring(protocol_info, encoding="utf-8")) if protocol_info is not None else {}
        signature_info = find_first(response_root, "SignedInfo")
        signed_digest = find_first(signature_info, "DigestValue") if signature_info is not None else None
        key = identifier[3:] if identifier.startswith("NFe") else ""
        if (
            key == expected_key
            and details.get("chave") == expected_key
            and details.get("codigo_status") == "100"
            and re.fullmatch(r"\d{15}", details.get("protocolo", ""))
            and signed_digest is not None
            and details.get("digest")
            and (signed_digest.text or "").strip() == details["digest"]
        ):
            return response_xml

    retorno_xml = decode_hex_xml(xml_retorno_value)
    retorno_root = parse_xml(retorno_xml)
    source_root = parse_xml(source_xml)
    if retorno_root is None or source_root is None:
        return b""

    note = find_first(source_root, "NFe")
    if note is None and local_name(source_root) == "NFe":
        note = source_root
    protocol = find_first(retorno_root, "protNFe")
    if note is None or protocol is None:
        return b""
    note_info = find_first(note, "infNFe")
    note_id = note_info.attrib.get("Id", "") if note_info is not None else ""
    key = note_id[3:] if note_id.startswith("NFe") else ""
    if key != expected_key:
        return b""

    protocol_info = find_first(protocol, "infProt")
    if protocol_info is None:
        return b""
    details = authorization_details(ET.tostring(protocol_info, encoding="utf-8"))
    if details.get("chave") != expected_key or details.get("codigo_status") != "100":
        return b""
    if not re.fullmatch(r"\d{15}", details.get("protocolo", "")):
        return b""

    signature_info = find_first(note, "SignedInfo")
    signed_digest = find_first(signature_info, "DigestValue") if signature_info is not None else None
    if signed_digest is None or not details.get("digest") or (signed_digest.text or "").strip() != details["digest"]:
        return b""

    namespace = f"{{{NFE_NAMESPACE}}}"
    result = ET.Element(f"{namespace}nfeProc", {"versao": protocol.attrib.get("versao", "4.00")})
    result.append(note)
    result.append(protocol)
    serialized = ET.tostring(result, encoding="utf-8", xml_declaration=True)
    return serialized if len(serialized) <= MAX_XML_BYTES else b""


def is_processed_authorized_xml(content):
    root = parse_xml(content)
    if root is None or local_name(root) != "nfeProc":
        return False
    note = find_first(root, "NFe")
    note_info = find_first(note, "infNFe") if note is not None else None
    note_id = note_info.attrib.get("Id", "") if note_info is not None else ""
    note_key = note_id[3:] if note_id.startswith("NFe") else ""
    details = authorization_details(ET.tostring(root, encoding="utf-8"))
    return (
        bool(re.fullmatch(r"\d{44}", note_key))
        and details.get("chave") == note_key
        and details.get("codigo_status") == "100"
        and bool(re.fullmatch(r"\d{15}", details.get("protocolo", "")))
    )
