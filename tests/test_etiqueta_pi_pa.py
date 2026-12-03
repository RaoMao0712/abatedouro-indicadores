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
    assert "W2W-TESTE-" + nome.upper() in texto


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


@pytest.mark.parametrize("classes, esperado", [
    ([], ("NEUTRO", "VAZIO")), (["PI", "PI"], ("PI", "INTERMEDIÁRIO")),
    (["PA", "PA"], ("PA", "ACABADO")), (["PI", "PA"], ("NEUTRO", "MISTO PI/PA")),
    (["PA", None], ("NEUTRO", "INDEFINIDA")),
])
def test_classificacao_do_conteudo_do_pallet(classes, esperado):
    classe, texto = perfil_pallet(classes)
    assert classe == esperado[0] and esperado[1] in texto


def test_pallet_operacional_pa_sem_medicao_total():
    pallet = {"codigo": "PALT-000123", "ops_texto": "58", "totais": {"bandejas": 0, "pacotes": 4, "aves": 8},
              "caixas": [{"sku": "Outro SKU", "galinhas_por_pacote": 2, "peso_liquido": None}]}
    texto = PdfReader(BytesIO(gerar_pdf_pallet(pallet, 1))).pages[0].extract_text()
    assert "PA — PRODUTO ACABADO" in texto
    assert "Outro SKU V2" in texto
    assert "Peso: não aferido" in texto
