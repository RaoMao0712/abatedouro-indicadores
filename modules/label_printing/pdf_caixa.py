"""Emissão manual e consulta de identidade das caixas PA."""

import re
from decimal import Decimal, InvalidOperation
from io import BytesIO

from reportlab.graphics.barcode.code128 import Code128
from reportlab.lib.units import mm
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.pdfgen.canvas import Canvas

from config import ESTABELECIMENTO_DOCUMENTO, MARCA_SISTEMA
from database import DATABASE_URL, q, transaction
from modules.producao.etiquetas import formatar_data

from .services import _auditar, buscar_caixa_etiqueta_cursor, caixa_etiqueta_inativa


def identificador_caixa(caixa_id):
    return f"CX-{caixa_id:09d}"


def id_identificador_caixa(codigo):
    if not re.fullmatch(r"CX-[0-9]{9,10}", codigo):
        return None
    caixa_id = int(codigo[3:])
    if not 0 < caixa_id <= 2147483647 or identificador_caixa(caixa_id) != codigo:
        return None
    return caixa_id


def consultar_caixa_codigo(codigo):
    caixa_id = id_identificador_caixa(codigo)
    if caixa_id is None:
        raise LookupError("Identificador de caixa inválido.")
    with transaction() as conn:
        caixa, ops = buscar_caixa_etiqueta_cursor(conn.cursor(), caixa_id)
        return {
            "id": caixa_id,
            "identificador": codigo,
            "codigo_caixa": caixa["codigo_caixa"],
            "ops": [op["op_id"] for op in ops],
            "produto": caixa["sku"],
            "status": caixa["status"],
            "inativa": caixa_etiqueta_inativa(caixa, ops),
        }


def _gerar_pdf(codigo, linhas):
    buffer = BytesIO()
    largura = 100 * mm
    pdf = Canvas(buffer, pagesize=(largura, 50 * mm), invariant=True)
    pdf.setTitle(f"Etiqueta {codigo}")
    pdf.setViewerPreference("PrintScaling", "None")
    for texto, altura, tamanho, fonte in linhas:
        texto = " ".join(texto.split())
        medida = stringWidth(texto, fonte, tamanho)
        tamanho *= min(1, 94 * mm / medida)
        if tamanho < 6:
            raise ValueError("O conteúdo oficial é extenso demais para a etiqueta de 100 × 50 mm.")
        pdf.setFont(fonte, tamanho)
        pdf.drawString(3 * mm, altura * mm, texto)

    barras = Code128(codigo, barWidth=0.375 * mm, barHeight=16 * mm,
                     lquiet=4 * mm, rquiet=4 * mm, quiet=True)
    barras.drawOn(pdf, (largura - barras.width) / 2, 9 * mm)
    pdf.setFont("Helvetica", 10)
    pdf.drawCentredString(largura / 2, 4.5 * mm, codigo)
    pdf.showPage()
    pdf.save()
    return buffer.getvalue()


def gerar_etiqueta_teste():
    return _gerar_pdf("W2W-TESTE-100X50", [
        (MARCA_SISTEMA, 44, 10, "Helvetica-Bold"),
        ("ETIQUETA DE TESTE — NÃO UTILIZAR NO ESTOQUE REAL", 36, 10, "Helvetica-Bold"),
        ("Code 128 · 100 × 50 mm · Tamanho real (100%)", 30, 9, "Helvetica"),
    ])


def _decimal_positivo(valor, campo):
    try:
        numero = Decimal(str(valor))
        if numero.is_finite() and numero > 0:
            return numero
    except InvalidOperation:
        pass
    raise ValueError(f"Caixa sem {campo} oficial válido.")


def solicitar_pdf_caixa(caixa_id, *, usuario, perfil):
    with transaction() as conn:
        cursor = conn.cursor()
        if not DATABASE_URL:
            cursor.execute("BEGIN IMMEDIATE")
        caixa, ops = buscar_caixa_etiqueta_cursor(cursor, caixa_id, bloquear=True)
        if caixa_etiqueta_inativa(caixa, ops):
            raise ValueError("Caixa ou OP invalidada, cancelada ou estornada.")
        caixa = dict(caixa)
        if str(caixa.get("unidade_estoque") or "CAIXA").upper() != "CAIXA":
            raise ValueError("Registro de estoque sem caixa física individual.")
        if not ops or any(not op["status"] for op in ops):
            raise ValueError("Caixa sem vínculo completo com a OP de produção.")
        produto = str(caixa["sku"] or "").strip()
        data = formatar_data(caixa["data_fabricacao"])
        if not produto or not data:
            raise ValueError("Caixa sem produto ou data de fabricação registrada.")
        peso = _decimal_positivo(caixa["peso_liquido"], "peso líquido")
        quantidade = _decimal_positivo(caixa["quantidade_bandejas"], "total de bandejas/unidades").normalize()
        op_ids = [op["op_id"] for op in ops]
        codigo = identificador_caixa(caixa_id)
        pdf = _gerar_pdf(codigo, [
            (f"{ESTABELECIMENTO_DOCUMENTO} · {MARCA_SISTEMA}", 43, 9, "Helvetica-Bold"),
            (produto, 36, 14, "Helvetica-Bold"),
            (f"OP {', '.join(map(str, op_ids))}  |  Produção {data}", 31, 9, "Helvetica"),
            (f"Bandejas/unidades {quantidade:f}  |  Peso líquido {peso:.3f} kg".replace(".", ","),
             26.5, 10, "Helvetica-Bold"),
        ])
        cursor.execute(q("""
            SELECT 1 FROM label_print_audit_events
            WHERE entity_type='BOX' AND entity_uuid=? AND action='PDF_IMPRESSAO_SOLICITADA'
            LIMIT 1
        """), (str(caixa_id),))
        acao = "PDF_REIMPRESSAO_SOLICITADA" if cursor.fetchone() else "PDF_IMPRESSAO_SOLICITADA"
        _auditar(cursor, "BOX", caixa_id, acao, ator=usuario,
                 detalhes={"identificador": codigo, "op_ids": op_ids, "perfil": perfil})
        return codigo, pdf
