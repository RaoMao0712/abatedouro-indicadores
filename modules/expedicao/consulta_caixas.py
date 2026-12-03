"""Pesquisa de caixas físicas PA para consulta, independente da elegibilidade para expedição."""

from collections import defaultdict
from datetime import date

from database import q, transaction
from modules.label_printing.pdf_caixa import id_identificador_caixa
from modules.logistica.identidade import eh_codigo_logistico


CAIXAS_POR_PAGINA = 25
CAMPOS_CONSULTA_CAIXAS = ("data_inicial", "data_final", "pallet", "numero_op", "numero_caixa")


def _data_filtro(valor, nome):
    if not valor:
        return None
    try:
        data = date.fromisoformat(valor)
        if data.isoformat() == valor:
            return valor
    except ValueError:
        pass
    raise ValueError(f"Informe uma {nome} válida.")


def pesquisar_caixas(filtros, pagina):
    inicio = _data_filtro(filtros["data_inicial"], "data inicial")
    fim = _data_filtro(filtros["data_final"], "data final")
    if inicio and fim and inicio > fim:
        raise ValueError("A data inicial deve ser anterior ou igual à data final.")

    condicoes = ["UPPER(COALESCE(NULLIF(cx.unidade_estoque, ''), 'CAIXA')) = 'CAIXA'"]
    params = []
    if inicio:
        condicoes.append("cx.data_fabricacao >= ?")
        params.append(inicio)
    if fim:
        condicoes.append("cx.data_fabricacao <= ?")
        params.append(fim)
    if filtros["pallet"]:
        condicoes.append("UPPER(p.codigo) = ?")
        params.append(filtros["pallet"].upper())
    if filtros["numero_op"]:
        numero = filtros["numero_op"]
        if not numero.isascii() or not numero.isdecimal() or len(numero) > 10 or not 0 < int(numero) <= 2147483647:
            raise ValueError("Informe um número de OP válido.")
        condicoes.append("""EXISTS (
            SELECT 1 FROM pa_caixa_composicao comp
            WHERE comp.caixa_id = cx.id AND comp.op_id = ?
        )""")
        params.append(int(numero))
    if filtros["numero_caixa"]:
        codigo = filtros["numero_caixa"].upper()
        identificador = id_identificador_caixa(codigo)
        if eh_codigo_logistico(codigo):
            condicoes.append("""(UPPER(cx.codigo_caixa) = ? OR EXISTS (
                SELECT 1 FROM unidades_logisticas ul
                WHERE ul.codigo=? AND ul.caixa_legada_id=cx.id
                  AND NOT EXISTS (SELECT 1 FROM pa_caixas legado WHERE UPPER(legado.codigo_caixa)=?)
            ))""")
            params.extend((codigo, codigo, codigo))
        elif identificador is None:
            condicoes.append("UPPER(cx.codigo_caixa) = ?")
            params.append(codigo)
        else:
            condicoes.append("(cx.id = ? OR UPPER(cx.codigo_caixa) = ?)")
            params.extend((identificador, codigo))

    origem = """
        FROM pa_caixas cx
        LEFT JOIN pallet_caixas_atuais vinculo ON vinculo.caixa_id = cx.id
        LEFT JOIN pallets p ON p.id = vinculo.pallet_id
        WHERE
    """ + " AND ".join(condicoes)
    with transaction() as conn:
        cursor = conn.cursor()
        cursor.execute(q("SELECT COUNT(*) AS total " + origem), params)
        total = cursor.fetchone()["total"]
        paginas = max(1, (total + CAIXAS_POR_PAGINA - 1) // CAIXAS_POR_PAGINA)
        pagina = min(max(pagina, 1), paginas)
        cursor.execute(q("""
            SELECT cx.id, cx.codigo_caixa, cx.sku, cx.data_fabricacao,
                   cx.quantidade_bandejas, cx.peso_liquido, cx.status, p.codigo AS pallet
        """ + origem + """
            ORDER BY cx.criado_em DESC NULLS LAST, cx.id DESC
            LIMIT ? OFFSET ?
        """), (*params, CAIXAS_POR_PAGINA, (pagina - 1) * CAIXAS_POR_PAGINA))
        caixas = [dict(linha) for linha in cursor.fetchall()]
        if caixas:
            marcadores = ",".join("?" for _ in caixas)
            cursor.execute(q(f"""
                SELECT DISTINCT caixa_id, op_id FROM pa_caixa_composicao
                WHERE caixa_id IN ({marcadores}) ORDER BY caixa_id, op_id
            """), [caixa["id"] for caixa in caixas])
            ops_por_caixa = defaultdict(list)
            for linha in cursor.fetchall():
                ops_por_caixa[linha["caixa_id"]].append(linha["op_id"])
            for caixa in caixas:
                caixa["ops"] = ops_por_caixa[caixa["id"]]
    return {"caixas": caixas, "total": total, "pagina": pagina, "paginas": paginas}
