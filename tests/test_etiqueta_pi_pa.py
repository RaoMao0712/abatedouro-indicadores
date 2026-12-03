from io import BytesIO

import pytest
from pypdf import PdfReader
from reportlab.lib.units import mm

from modules.expedicao.etiqueta_pallet import gerar_pdf_pallet
from modules.label_printing.layout_pdf import AMOSTRAS, gerar_amostra, gerar_etiqueta_pdf, perfil_pallet, peso_texto


@pytest.mark.parametrize("nome", AMOSTRAS)
def test_amostra_vetorial_no_tamanho_e_namespace_reservados(nome):
    pdf = PdfReader(BytesIO(gerar_amostra(nome)))
    assert len(pdf.pages) == 1
    pagina = pdf.pages[0]
    assert float(pagina.mediabox.width) == pytest.approx(100 * mm)
    assert float(pagina.mediabox.height) == pytest.approx(50 * mm)
    assert not pagina.images
    assert pdf.trailer["/Root"]["/ViewerPreferences"]["/PrintScaling"] == "/None"
    texto = pagina.extract_text()
    assert "ETIQUETA DE TESTE — SEM VALOR OPERACIONAL" in texto
    assert ("W2W-TESTE-PALT-000001" if nome.startswith("pallet-") else "W2W-TESTE-" + nome.upper()) in texto


def test_classificacao_independe_do_produto_e_nao_deduz_peso():
    for classe, titulo, cor in (("PI", "PRODUTO INTERMEDIÁRIO", [0, 0, 0]),
                               ("PA", "PRODUTO ACABADO", [1, 1, 1])):
        pdf = gerar_etiqueta_pdf("UL-ABCDEFABCDEFABCDEFABCDEFABCDEFAB", classe=classe,
                               produto="Mesmo SKU · V2", detalhes=("12 aves", peso_texto(None)))
        pagina = PdfReader(BytesIO(pdf)).pages[0]
        assert titulo in pagina.extract_text()
        assert "Peso: não aferido" in pagina.extract_text()
        operacoes = pagina.get_contents().operations
        cores = [list(args) for args, op in operacoes if op == b"rg"]
        assert cores[:3] == [cor, [1 - componente for componente in cor], [1, 1, 1]]
        assert cores[-1] == [0, 0, 0]


@pytest.mark.parametrize("status, esperado", [
    ("ABERTO", "ABERTO"), ("EM_FORMACAO", "ABERTO"), ("DISPONIVEL", "ABERTO"),
    ("RESERVADO", "ABERTO"), ("PARCIALMENTE_CARREGADO", "ABERTO"),
    ("CARREGADO", "ABERTO"), ("CANCELADO", "ABERTO"), ("ENCERRADO", "ENCERRADO"),
])
def test_estado_define_os_dois_perfis(status, esperado):
    assert perfil_pallet(status) == esperado


@pytest.mark.parametrize("status, fundo", [("ABERTO", 1), ("ENCERRADO", 0)])
def test_pallet_preserva_codigo_e_independe_do_conteudo(status, fundo):
    pallet = {"codigo": "PALT-000123", "status": status, "caixas": []}
    vazio = gerar_pdf_pallet(pallet, 1)
    pallet["caixas"] = [{"sku": "PI"}, {"sku": "PA"}]
    assert gerar_pdf_pallet(pallet, 1) == vazio
    pagina = PdfReader(BytesIO(vazio)).pages[0]
    assert status in pagina.extract_text() and "PALT-000123" in pagina.extract_text()
    cores = [list(args) for args, op in pagina.get_contents().operations if op == b"rg"]
    assert cores[:3] == [[fundo]*3, [1-fundo]*3, [1]*3]
