"""Camada de persistencia do modulo de Producao."""

from database import conectar, q
from modules.parceiros.services import normalizar_nome


def consultar_relatorio_ordens(situacao, produto, numero, pagina, *, imprimir=False):
    condicoes = ["UPPER(status) IN ('ABERTA', 'ENCERRADA')"]
    parametros = []
    if situacao:
        condicoes.append("UPPER(status) = ?")
        parametros.append(situacao)
    if produto:
        condicoes.append("sku = ?")
        parametros.append(produto)
    if numero:
        condicoes.append("CAST(id AS TEXT) = ?")
        parametros.append(numero)
    filtro = " AND ".join(condicoes)
    conexao = conectar()
    try:
        cursor = conexao.cursor()
        cursor.execute(q(f"SELECT COUNT(*) AS total FROM ordens_producao WHERE {filtro}"), parametros)
        total = cursor.fetchone()["total"]
        por_pagina = 25
        paginas = max(1, (total + por_pagina - 1) // por_pagina)
        pagina = min(pagina, paginas)
        consulta = f"""
            SELECT id, UPPER(status) AS situacao, sku, quantidade_aves
            FROM ordens_producao WHERE {filtro} ORDER BY id DESC
        """
        if not imprimir:
            consulta += " LIMIT ? OFFSET ?"
            parametros.extend((por_pagina, (pagina - 1) * por_pagina))
        cursor.execute(q(consulta), parametros)
        ordens = cursor.fetchall()
        cursor.execute("""
            SELECT DISTINCT sku FROM ordens_producao
            WHERE UPPER(status) IN ('ABERTA', 'ENCERRADA') AND sku <> ''
            ORDER BY sku
        """)
        produtos = [registro["sku"] for registro in cursor.fetchall()]
        return ordens, produtos, total, pagina, paginas
    finally:
        conexao.close()


STATUS_CONSULTA_OP = {
    "Aberta": ("Aberta",),
    "Encerrada": ("Encerrada",),
    "Estornada": ("Estornada", "Estornado"),
}


def _fornecedores_das_ordens(cursor):
    cursor.execute("""
        SELECT DISTINCT o.fornecedor_parceiro_id AS parceiro_id,
            COALESCE(NULLIF(TRIM(p.nome_fantasia), ''), NULLIF(TRIM(p.razao_social), ''),
                     TRIM(o.fornecedor)) AS nome,
            p.razao_social, TRIM(o.fornecedor) AS historico
        FROM ordens_producao o
        LEFT JOIN parceiros p ON p.id = o.fornecedor_parceiro_id
        WHERE o.fornecedor_parceiro_id IS NOT NULL
        ORDER BY parceiro_id, nome, historico
    """)
    grupos = {}
    aliases = {}
    for linha in cursor.fetchall():
        parceiro_id = linha["parceiro_id"]
        valor = str(parceiro_id)
        grupo = grupos.setdefault(valor, {
            "valor": valor, "nome": linha["nome"] or f"Parceiro #{parceiro_id}",
            "parceiro_id": parceiro_id, "nomes_legados": set(),
        })
        for alias in (grupo["nome"], linha["razao_social"], linha["historico"]):
            chave = normalizar_nome(alias)
            if chave:
                aliases.setdefault(chave, set()).add(valor)

    cursor.execute("""
        SELECT DISTINCT TRIM(fornecedor) AS nome
        FROM ordens_producao
        WHERE fornecedor_parceiro_id IS NULL AND TRIM(fornecedor) <> ''
        ORDER BY nome
    """)
    for linha in cursor.fetchall():
        nome = linha["nome"]
        chave = normalizar_nome(nome)
        correspondencias = aliases.get(chave, set())
        valor = next(iter(correspondencias)) if len(correspondencias) == 1 else f"legado:{chave}"
        grupo = grupos.setdefault(valor, {
            "valor": valor, "nome": nome, "parceiro_id": None, "nomes_legados": set(),
        })
        grupo["nomes_legados"].add(nome)

    por_nome = {}
    for grupo in grupos.values():
        por_nome.setdefault(normalizar_nome(grupo["nome"]), []).append(grupo)
    for iguais in por_nome.values():
        if len(iguais) > 1:
            for grupo in iguais:
                parceiro_id = grupo["parceiro_id"]
                origem = f"parceiro #{parceiro_id}" if parceiro_id is not None else "legado"
                grupo["nome"] += f" ({origem})"
    return sorted(grupos.values(), key=lambda grupo: normalizar_nome(grupo["nome"]))


def consultar_ordens_filtradas(filtros, numero, pagina, *, erro=None):
    conexao = conectar()
    try:
        cursor = conexao.cursor()
        fornecedores = _fornecedores_das_ordens(cursor)
        fornecedor = next((item for item in fornecedores if item["valor"] == filtros.get("fornecedor")), None)
        opcoes = [{"valor": item["valor"], "nome": item["nome"]} for item in fornecedores]
        if erro:
            return [], opcoes, 0, 1, 1, erro

        condicoes = []
        parametros = []
        if numero is not None:
            condicoes.append("o.id = ?")
            parametros.append(numero)
        else:
            for campo, expressao in (("data_inicio", "o.data >= ?"), ("data_fim", "o.data <= ?")):
                if filtros.get(campo):
                    condicoes.append(expressao)
                    parametros.append(filtros[campo])
            if filtros.get("status"):
                estados = STATUS_CONSULTA_OP[filtros["status"]]
                condicoes.append("o.status IN (" + ", ".join("?" for _ in estados) + ")")
                parametros.extend(estados)
            if filtros.get("fornecedor"):
                if not fornecedor:
                    return [], opcoes, 0, 1, 1, "Selecione um fornecedor disponível."
                correspondencias = []
                if fornecedor["parceiro_id"] is not None:
                    correspondencias.append("o.fornecedor_parceiro_id = ?")
                    parametros.append(fornecedor["parceiro_id"])
                if fornecedor["nomes_legados"]:
                    nomes = sorted(fornecedor["nomes_legados"])
                    correspondencias.append(
                        "(o.fornecedor_parceiro_id IS NULL AND TRIM(o.fornecedor) IN ("
                        + ", ".join("?" for _ in nomes) + "))"
                    )
                    parametros.extend(nomes)
                condicoes.append("(" + " OR ".join(correspondencias) + ")")

        filtro = "WHERE " + " AND ".join(condicoes) if condicoes else ""
        cursor.execute(q(f"SELECT COUNT(*) AS total FROM ordens_producao o {filtro}"), parametros)
        total = cursor.fetchone()["total"]
        por_pagina = 25
        paginas = max(1, (total + por_pagina - 1) // por_pagina)
        pagina = min(pagina, paginas)
        cursor.execute(q(f"""
            SELECT o.id, o.data, o.sku, o.status,
                COALESCE(NULLIF(TRIM(p.nome_fantasia), ''), NULLIF(TRIM(p.razao_social), ''),
                         NULLIF(TRIM(o.fornecedor), '')) AS fornecedor
            FROM ordens_producao o
            LEFT JOIN parceiros p ON p.id = o.fornecedor_parceiro_id
            {filtro}
            ORDER BY o.data DESC NULLS LAST, o.id DESC
            LIMIT ? OFFSET ?
        """), [*parametros, por_pagina, (pagina - 1) * por_pagina])
        return cursor.fetchall(), opcoes, total, pagina, paginas, None
    finally:
        conexao.close()
