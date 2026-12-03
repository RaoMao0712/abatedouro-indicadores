"""Emissão manual e consulta de identidade das caixas PA."""

import re
from decimal import Decimal, InvalidOperation
from database import DATABASE_URL, q, transaction
from modules.producao.etiquetas import formatar_data

from .layout_pdf import gerar_amostra, gerar_etiqueta_pdf, peso_texto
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


def gerar_etiqueta_teste():
    return gerar_amostra("caixa-pa-cortada")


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
        # Este fluxo consulta exclusivamente pa_caixas, fonte de PA.
        pdf = gerar_etiqueta_pdf(
            codigo, classe="PA", produto=produto, detalhes=(
                f"OP {', '.join(map(str, op_ids))}  |  Produção {data}",
                f"Bandejas/unidades {quantidade:f}".replace(".", ",") + f"  |  {peso_texto(peso)}",
            ),
        )
        cursor.execute(q("""
            SELECT 1 FROM label_print_audit_events
            WHERE entity_type='BOX' AND entity_uuid=? AND action='PDF_IMPRESSAO_SOLICITADA'
            LIMIT 1
        """), (str(caixa_id),))
        acao = "PDF_REIMPRESSAO_SOLICITADA" if cursor.fetchone() else "PDF_IMPRESSAO_SOLICITADA"
        _auditar(cursor, "BOX", caixa_id, acao, ator=usuario,
                 detalhes={"identificador": codigo, "op_ids": op_ids, "perfil": perfil})
        return codigo, pdf
