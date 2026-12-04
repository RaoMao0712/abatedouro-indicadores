"""Fluxo HTTP de Retrabalho em PostgreSQL local descartável."""

import os
from urllib.parse import urlsplit

import pytest


def test_retrabalho_postgresql(monkeypatch):
    dsn = os.environ.get("PG_RETRABALHO_TEST_DSN")
    if not dsn:
        pytest.skip("PostgreSQL descartável não configurado")
    destino = urlsplit(dsn)
    assert destino.hostname == "127.0.0.1"
    assert destino.path == "/w2w_retrabalho_test"
    monkeypatch.setenv("DATABASE_URL", dsn)

    from app import app
    from database import transaction
    from modules.cmv.services import registrar_camada
    from modules.expedicao.consolidado_estoque import consolidar_estoque_camara
    from modules.retrabalho.services import obter_detalhe_retrabalho

    def consultar(sql, params=()):
        with transaction() as conn:
            cursor = conn.cursor()
            cursor.execute(sql, params)
            return cursor.fetchone()

    def cliente(perfil):
        client = app.test_client()
        if perfil:
            with client.session_transaction() as sessao:
                sessao.update(usuario_id=900, nome="Teste " + perfil, perfil=perfil)
        return client

    clientes = {perfil: cliente(perfil) for perfil in (
        "admin", "pcp", "producao", "qualidade", "gerencia", "manutencao", None,
    )}
    admin = clientes["admin"]
    qualidade = clientes["qualidade"]
    fila = "/retrabalho?aguardando_liberacao=1"
    for perfil, client in clientes.items():
        lista = client.get("/retrabalho")
        novo = client.get("/retrabalho/novo")
        if perfil in ("manutencao", None):
            assert lista.status_code == novo.status_code == 302
            continue
        assert lista.status_code == 200
        assert novo.status_code == (302 if perfil == "qualidade" else 200)
        inicio = client.get("/inicio").get_data(as_text=True)
        assert 'data-domain="producao"' in inicio
        producao = client.get('/dashboard').get_data(as_text=True)
        assert 'href="/retrabalho"' in producao
        assert (f'href="{fila}"' in client.get('/sgi/qualidade').get_data(as_text=True)) == (perfil in ("admin", "qualidade", "gerencia"))
        assert ('href="/retrabalho/novo"' in lista.get_data(as_text=True)) == (perfil != "qualidade")

    local = consultar("SELECT id FROM locais_estoque WHERE nome = 'Abatedouro'")["id"]
    op = consultar("""
        INSERT INTO ordens_producao (data, sku, fornecedor, quantidade_aves,
            peso_vivo, peso_medio, status)
        VALUES ('2026-12-04', 'Galinha Inteira', 'Fixture RT', 1200, 3000, 2.5, 'Encerrada')
        RETURNING id
    """)["id"]
    origem = consultar("""
        INSERT INTO pa_caixas (
            codigo_caixa, sku, data_fabricacao, data_validade, status, origem,
            local_estoque_id, estoque_operacional, condicao, disponibilidade, zona_estoque,
            unidade_estoque, apresentacao, galinhas_por_pacote, quantidade_pacotes,
            quantidade_galinhas, quantidade_pacotes_reservados
        ) VALUES ('RT-TESTE-V1', 'Galinha Inteira', '2026-12-04', '2027-12-04', 'Em estoque',
                  'Embalagem Primaria', %s, 1, 'CONFORME', 'DISPONIVEL', 'Conforme',
                  'PACOTE', 'Pacote com 1 galinha inteira', 1, 1200, 1200, 0)
        RETURNING id
    """, (local,))["id"]
    with transaction() as conn:
        conn.cursor().execute("""
            INSERT INTO pa_caixa_composicao (caixa_id, op_id, quantidade_bandejas)
            VALUES (%s, %s, 1200)
        """, (origem, op))
    registrar_camada(
        produto="Galinha Inteira", unidade="UN", data_entrada="2026-12-04",
        quantidade=1200, custo_unitario=5, custo_conhecido=True,
        origem_tipo="OP", origem_id=str(op), idempotency_key="RT-TESTE-CMV",
    )

    def caixa(caixa_id):
        return consultar("SELECT * FROM pa_caixas WHERE id = %s", (caixa_id,))

    def abrir():
        elegiveis = admin.get("/retrabalho/origens-elegiveis", query_string={
            "sku": "Galinha Inteira", "unidade_estoque": "PACOTE",
        }).get_json()["origens"]
        assert any(item["caixa_id"] == origem and item["quantidade_pacotes"] == 1200
                   for item in elegiveis)
        resposta = admin.post("/retrabalho/novo", data={
            "motivo": "Reembalagem V1 para V2", "data_retrabalho": "2026-12-04",
            "sku_origem": "Galinha Inteira", "sku_destino": "Galinha Inteira",
            "unidade_estoque_origem": "PACOTE", "unidade_estoque_destino": "PACOTE",
            "galinhas_por_pacote_destino": 2, "origem_caixa_id": origem,
            f"origem_quantidade_{origem}": 1200,
        })
        assert resposta.status_code == 302 and resposta.location != "/retrabalho/novo"
        assert caixa(origem)["quantidade_pacotes_reservados"] == 1200
        return resposta.location, int(resposta.location.rsplit("/", 1)[1])

    def encerrar(url, ordem):
        resposta = admin.post(url + "/encerrar", data={
            "quantidade_apontada_destino": 600, "data_fabricacao_destino": "2026-12-04",
            "data_validade_destino": "2027-12-04", "local_estoque_id_destino": local,
            "quantidade_perda": 0,
        })
        assert resposta.location == url
        detalhe = obter_detalhe_retrabalho(ordem)
        assert detalhe["status"] == "ENCERRADA"
        return detalhe

    url, ordem = abrir()
    assert admin.post(url + "/cancelar", data={"justificativa": "Teste de cancelamento"}).location == url
    assert obter_detalhe_retrabalho(ordem)["status"] == "CANCELADA"
    assert caixa(origem)["quantidade_pacotes_reservados"] == 0
    assert caixa(origem)["quantidade_pacotes"] == 1200

    url, ordem = abrir()
    encerrar(url, ordem)
    assert admin.post(url + "/estornar", data={"justificativa": "Teste de estorno"}).location == url
    assert obter_detalhe_retrabalho(ordem)["status"] == "ESTORNADA"
    assert caixa(origem)["quantidade_pacotes"] == 1200

    url, ordem = abrir()
    detalhe = encerrar(url, ordem)
    assert detalhe["origens"][0]["op_id_origem"] == op
    assert detalhe["origens"][0]["quantidade_consumida"] == 1200
    assert not detalhe["quantidade_perda"]
    saida = detalhe["saidas"][0]["caixa_id_destino"]
    assert caixa(origem)["quantidade_galinhas"] == caixa(origem)["quantidade_pacotes"] == 0
    assert caixa(saida)["quantidade_pacotes"] == 600
    assert caixa(saida)["quantidade_galinhas"] == 1200
    assert caixa(saida)["disponibilidade"] == "PENDENTE_OP"
    camada = consultar("""
        SELECT quantidade_inicial * custo_unitario AS valor FROM cmv_camadas
        WHERE origem_tipo = 'RETRABALHO' AND origem_id = %s
    """, (str(ordem),))
    assert camada["valor"] == 6000

    assert url.encode() in qualidade.get(fila).data
    for perfil, client in clientes.items():
        response = client.get(url)
        if perfil in ("manutencao", None):
            assert response.status_code == 302
            continue
        assert response.status_code == 200
        assert ((url + "/liberar").encode() in response.data) == (perfil in ("admin", "qualidade", "gerencia"))
        assert ((url + "/estornar").encode() in response.data) == (perfil in ("admin", "gerencia"))
    assert clientes["pcp"].post(url + "/liberar").location == "/inicio"
    assert qualidade.post(url + "/liberar").location == url
    assert url.encode() not in qualidade.get(fila).data
    assert caixa(saida)["disponibilidade"] == "DISPONIVEL"
    grupos = {grupo["chave"]: grupo for grupo in consolidar_estoque_camara()["grupos"]}
    assert grupos["galinha_inteira_v1"]["situacoes"]["disponivel"]["quantidades"]["pacotes"] == 0
    quantidades = grupos["galinha_inteira_v2"]["situacoes"]["disponivel"]["quantidades"]
    assert (quantidades["pacotes"], quantidades["galinhas"]) == (600, 1200)

