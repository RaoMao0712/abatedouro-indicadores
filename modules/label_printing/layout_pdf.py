"""Perfil visual e renderização vetorial de etiquetas logísticas de 100 × 50 mm."""

from io import BytesIO

from reportlab.graphics.barcode.code128 import Code128
from reportlab.lib.colors import black, white
from reportlab.lib.units import mm
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.pdfgen.canvas import Canvas

from config import ESTABELECIMENTO_DOCUMENTO, MARCA_SISTEMA


PERFIS = {
    "PI": ("PI — PRODUTO INTERMEDIÁRIO", black, white),
    "PA": ("PA — PRODUTO ACABADO", white, black),
    "NEUTRO": ("PALLET NEUTRO", white, black),
}


def perfil_pallet(classificacoes):
    classes = set(classificacoes)
    if classes == {"PI"} or classes == {"PA"}:
        perfil = next(iter(classes))
        return perfil, PERFIS[perfil][0]
    if not classes:
        return "NEUTRO", "PALLET NEUTRO — VAZIO"
    if classes == {"PI", "PA"}:
        return "NEUTRO", "PALLET NEUTRO — CONTEÚDO MISTO PI/PA"
    return "NEUTRO", "PALLET NEUTRO — CLASSIFICAÇÃO INDEFINIDA"


def _texto(pdf, valor, y, tamanho, *, forte=False, centro=False):
    texto = " ".join(str(valor).split())
    if not texto:
        return
    fonte = "Helvetica-Bold" if forte else "Helvetica"
    tamanho = min(tamanho, tamanho * 94 * mm / stringWidth(texto, fonte, tamanho))
    if tamanho < 6:
        raise ValueError("O conteúdo é extenso demais para a etiqueta de 100 × 50 mm.")
    pdf.setFont(fonte, tamanho)
    if centro:
        pdf.drawCentredString(50 * mm, y * mm, texto)
    else:
        pdf.drawString(3 * mm, y * mm, texto)


def gerar_etiqueta_pdf(codigo, *, classe, produto, detalhes=(), titulo=None, teste=False):
    cabecalho, fundo, texto = PERFIS[classe]
    if len(detalhes) > (2 if teste else 3):
        raise ValueError("A etiqueta tem campos demais para o tamanho de 100 × 50 mm.")
    buffer = BytesIO()
    pdf = Canvas(buffer, pagesize=(100 * mm, 50 * mm), invariant=True)
    pdf.setTitle(f"Etiqueta {codigo}")
    pdf.setViewerPreference("PrintScaling", "None")
    pdf.setFillColor(fundo)
    pdf.rect(0, 0, 100 * mm, 50 * mm, stroke=0, fill=1)
    pdf.setFillColor(texto)
    pdf.setStrokeColor(texto)
    _texto(pdf, f"{MARCA_SISTEMA} · {ESTABELECIMENTO_DOCUMENTO}", 44.5, 8, forte=True)
    _texto(pdf, titulo or cabecalho, 39.9, 11, forte=True)
    pdf.line(3 * mm, 38.7 * mm, 97 * mm, 38.7 * mm)
    _texto(pdf, produto, 33.5, 13, forte=True)
    if teste:
        _texto(pdf, "ETIQUETA DE TESTE — SEM VALOR OPERACIONAL", 30, 8, forte=True)
    for y, linha in zip((26.5, 23.4) if teste else (29.6, 26.5, 23.4), detalhes):
        _texto(pdf, linha, y, 8.3)
    pdf.line(3 * mm, 22 * mm, 97 * mm, 22 * mm)

    # As margens brancas de 4 mm são maiores que dez módulos na largura nominal.
    quiet = 4 * mm
    barras = Code128(codigo, barWidth=0.375 * mm, barHeight=11 * mm, lquiet=quiet, rquiet=quiet)
    if barras.validate() != codigo:
        raise ValueError("Identificador incompatível com Code 128.")
    if barras.width > 94 * mm:
        modulo = barras.barWidth * (94 * mm - 2 * quiet) / (barras.width - 2 * quiet)
        if modulo < 0.2 * mm:
            raise ValueError("Identificador extenso demais para leitura na etiqueta de 100 × 50 mm.")
        barras = Code128(codigo, barWidth=modulo, barHeight=11 * mm, lquiet=quiet, rquiet=quiet)
    pdf.setFillColor(white)
    pdf.rect(3 * mm, 3 * mm, 94 * mm, 17.7 * mm, stroke=0, fill=1)
    pdf.setFillColor(black)
    barras.drawOn(pdf, (100 * mm - barras.width) / 2, 8 * mm)
    _texto(pdf, codigo, 4.6, 8, centro=True)
    pdf.showPage()
    pdf.save()
    return buffer.getvalue()


def peso_texto(peso):
    if peso is None:
        return "Peso: não aferido"
    return f"Peso líquido {peso:.3f} kg".replace(".", ",")


AMOSTRAS = {
    "caixa-pi": ("PI", "Galinhas inteiras aguardando corte", "24 aves", None, None),
    "caixa-pa-cortada": ("PA", "Galinha Cortada Congelada", "Bandejas/unidades 12", 10.0, None),
    "caixa-pa-v1": ("PA", "Galinha Inteira · V1", "8 pacotes · 1 ave por pacote", None, None),
    "caixa-pa-v2": ("PA", "Galinha Inteira · V2", "4 pacotes · 2 aves por pacote", None, None),
    "pallet-pi": ("PI", "Pallet · galinhas aguardando corte", "4 caixas · 96 aves", None, None),
    "pallet-pa": ("PA", "Pallet · Galinha Cortada Congelada", "8 caixas · 96 bandejas", 80.0, None),
    "pallet-neutro": ("NEUTRO", "Pallet logístico", "0 caixas", None, perfil_pallet([])[1]),
}


def gerar_amostra(nome):
    classe, produto, quantidade, peso, titulo = AMOSTRAS[nome]
    return gerar_etiqueta_pdf(
        "W2W-TESTE-" + nome.upper(), classe=classe, produto=produto, titulo=titulo, teste=True,
        detalhes=(f"OP 90001  |  Produção 03/12/2026" if nome != "pallet-neutro" else "Identificação de pallet vazio",
                  f"{quantidade}  |  {peso_texto(peso)}"),
    )
