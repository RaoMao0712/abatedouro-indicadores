import os
import pytest


@pytest.fixture(scope="module")
def ambiente():
    dsn = os.environ.get("PG_REPROCESSAMENTO_E2E_DSN")
    if not dsn:
        pytest.skip("PostgreSQL descartável não configurado")
    from urllib.parse import urlsplit
    assert urlsplit(dsn).hostname == "127.0.0.1"
    assert urlsplit(dsn).path == "/frigodatta_reprocessamento_e2e"
    os.environ["DATABASE_URL"] = dsn
    from app import app
    from database import transaction
    return app, transaction


def test_galinha_inteira_reseta_formacao_e_encerra_ciclo_2(ambiente):
    app, transaction = ambiente
    from flask import session
    from modules.expedicao.services import registrar_apontamento_embalagem_primaria
    from modules.producao.planejamento_reversao_op import registrar_previa_reprocessamento
    from modules.producao.reprocessamento_op import executar_reprocessamento_op
    from modules.producao.services import buscar_op_por_id

    with transaction() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO ordens_producao (data,sku,fornecedor,quantidade_aves,peso_vivo,peso_medio,
                status,estoque_classificacao)
            VALUES ('2026-11-27','Galinha Inteira','Fixture 129',8,20,2.5,'Aberta','POS_MARCO') RETURNING id
        """)
        op_id = cursor.fetchone()["id"]
    with app.test_request_context("/"):
        session.update(usuario_id=1, nome="Admin E2E", perfil="admin")
        primeiro = registrar_apontamento_embalagem_primaria(
            buscar_op_por_id(op_id), None, pacotes_1_ave=4, pacotes_2_aves=2,
        )
        previa = registrar_previa_reprocessamento(op_id, usuario="Admin E2E", perfil="admin")
        args = dict(usuario="Admin E2E", perfil="admin", motivo="Teste controlado", confirmacao=True)
        for etapa in ("apos_expedicao", "apos_pa", "apos_caixas", "apos_pi", "apos_invalidar_ciclo", "antes_novo_ciclo"):
            def falhar(atual):
                if atual == etapa:
                    raise RuntimeError(atual)
            with pytest.raises(RuntimeError, match=etapa):
                executar_reprocessamento_op(op_id, previa["plano_id"], checkpoint=falhar, **args)
            assert buscar_op_por_id(op_id)["status"] == "Encerrada"
        reset = executar_reprocessamento_op(op_id, previa["plano_id"], **args)
        assert reset["ciclo_atual"] == 2
        assert executar_reprocessamento_op(op_id, previa["plano_id"], **args)["ciclo_atual"] == 2
        segundo = registrar_apontamento_embalagem_primaria(
            buscar_op_por_id(op_id), None, pacotes_1_ave=2, pacotes_2_aves=3,
        )
    assert set(primeiro["codigos_lote"]).isdisjoint(segundo["codigos_lote"])
    assert all("-C2-" in codigo for codigo in segundo["codigos_lote"])
    assert buscar_op_por_id(op_id)["status"] == "Encerrada"
    cliente_http = app.test_client()
    with cliente_http.session_transaction() as sessao:
        sessao.update(usuario_id=1, nome="Admin E2E", perfil="producao")
    assert cliente_http.get(f"/op/{op_id}/reprocessar").status_code == 403
    with cliente_http.session_transaction() as sessao:
        sessao["perfil"] = "admin"
    resposta = cliente_http.get(f"/op/{op_id}/reprocessar")
    assert resposta.status_code == 200 and "Hash da prévia" in resposta.get_data(as_text=True)
    historico = cliente_http.get(f"/op/{op_id}/ciclos/1")
    assert historico.status_code == 200
    assert all(codigo in historico.get_data(as_text=True) for codigo in primeiro["codigos_lote"])
    assert all(codigo not in historico.get_data(as_text=True) for codigo in segundo["codigos_lote"])
    with transaction() as conn:
        cursor = conn.cursor()
        cursor.execute("""SELECT c.status, count(*) total FROM pa_caixas c
            JOIN pa_caixa_composicao p ON p.caixa_id=c.id WHERE p.op_id=%s GROUP BY c.status""", (op_id,))
        assert {linha["status"]: linha["total"] for linha in cursor.fetchall()} == {"Estornada": 2, "Em estoque": 2}
        cursor.execute("""SELECT count(*) total FROM estoque_eventos e JOIN pa_caixa_composicao p ON p.caixa_id=e.caixa_id
            WHERE p.op_id=%s AND e.acao='ESTORNO_CAIXA_EMBALAGEM' AND e.evento_origem_id IS NOT NULL""", (op_id,))
        assert cursor.fetchone()["total"] == 2


def criar_op_pg(transaction, sku, aves, fornecedor):
    with transaction() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO ordens_producao (data,sku,fornecedor,quantidade_aves,peso_vivo,peso_medio,
                status,estoque_classificacao)
            VALUES ('2026-11-27',%s,%s,%s,%s,2.5,'Aberta','POS_MARCO') RETURNING id
        """, (sku, fornecedor, aves, aves * 2.5))
        return cursor.fetchone()["id"]


def semear_caixa_cortada(cursor, op_id, codigo, bandejas):
    cursor.execute("""
        INSERT INTO pa_caixas (codigo_caixa,sku,data_fabricacao,data_validade,peso_bruto,peso_tara,
            peso_liquido,quantidade_bandejas,status,origem,local_estoque_id,estoque_operacional,
            condicao,disponibilidade,zona_estoque,unidade_estoque)
        VALUES (%s,'Galinha Cortada','2026-11-27','2027-11-27',10.5,.5,10,%s,'Em estoque',
            'Embalagem Secundaria',(SELECT id FROM locais_estoque WHERE nome='Abatedouro' LIMIT 1),
            0,'CONFORME','PENDENTE_OP','Conforme','CAIXA') RETURNING id
    """, (codigo, bandejas))
    caixa_id = cursor.fetchone()["id"]
    cursor.execute("INSERT INTO pa_caixa_composicao (caixa_id,op_id,quantidade_bandejas) VALUES (%s,%s,%s)",
                   (caixa_id, op_id, bandejas))
    return caixa_id


def test_consulta_parametrizada_de_caixas(ambiente):
    from modules.expedicao.palletizacao import criar_pallet
    from modules.label_printing.pdf_caixa import identificador_caixa

    app, transaction = ambiente
    op = criar_op_pg(transaction, "Galinha Cortada", 300, "Consulta PA")
    op_extra = criar_op_pg(transaction, "Galinha Cortada", 24, "Segunda OP da caixa")
    pallet = criar_pallet(usuario="Teste", idempotency_key="consulta-caixas-e2e")
    with transaction() as conn:
        cursor = conn.cursor()
        ids = [semear_caixa_cortada(cursor, op, f"CX-CONSULTA-{num:02}", 12) for num in range(28)]
        alvo = ids[0]
        cursor.execute("UPDATE pa_caixas SET data_fabricacao='2026-11-26' WHERE id=%s", (ids[1],))
        cursor.execute("UPDATE pa_caixas SET data_fabricacao='2026-11-28' WHERE id=%s", (ids[2],))
        cursor.execute("UPDATE pa_caixas SET status='Estornada' WHERE id=%s", (alvo,))
        cursor.execute("INSERT INTO pa_caixa_composicao (caixa_id,op_id,quantidade_bandejas) VALUES (%s,%s,2)",
                       (alvo, op_extra))
        cursor.execute("""INSERT INTO pallet_caixas_atuais (pallet_id,caixa_id,adicionado_por,evento_origem_id)
            SELECT %s,%s,'Teste',id FROM pallet_caixa_eventos WHERE pallet_id=%s""",
                       (pallet["id"], alvo, pallet["id"]))
        pacote = semear_caixa_cortada(cursor, op, "POSICAO-QUANTITATIVA", 12)
        cursor.execute("UPDATE pa_caixas SET unidade_estoque='PACOTE' WHERE id=%s", (pacote,))

    cliente = app.test_client()
    url = "/expedicao/consultar-caixas"
    assert cliente.get(url).status_code == 302
    with cliente.session_transaction() as sessao:
        sessao.update(usuario_id=1, nome="Expedição", perfil="expedicao")
    inicio = cliente.get("/expedicao")
    html_inicial = inicio.get_data(as_text=True)
    assert inicio.status_code == 200 and "Consultar caixas" in html_inicial
    assert "CX-CONSULTA-" not in html_inicial

    def busca(**filtros):
        resposta = cliente.get(url, query_string={"pesquisar": "1", **filtros}, headers={"X-Caixas-Resultados": "1"})
        assert resposta.headers["X-Caixas-Resultados"] == "1"
        assert resposta.headers["Cache-Control"] == "private, no-store"
        return resposta

    primeiro = busca(numero_op=op).get_data(as_text=True)
    assert primeiro.count("data-floating-url=") == 25
    assert primeiro.index("CX-CONSULTA-27") < primeiro.index("CX-CONSULTA-26")
    assert "28 caixa(s)" in primeiro and f"numero_op={op}" in primeiro and "pagina=2" in primeiro
    segunda = busca(numero_op=op, pagina=2).get_data(as_text=True)
    assert segunda.count("data-floating-url=") == 3
    assert "POSICAO-QUANTITATIVA" not in segunda
    for filtros in (
        {"numero_op": op_extra},
        {"pallet": pallet["codigo"].lower()},
        {"numero_caixa": "cx-consulta-00"},
        {"numero_caixa": identificador_caixa(alvo)},
        {"numero_op": op_extra, "pallet": pallet["codigo"], "numero_caixa": identificador_caixa(alvo),
         "data_inicial": "2026-11-27", "data_final": "2026-11-27"},
    ):
        html = busca(**filtros).get_data(as_text=True)
        assert html.count("data-floating-url=") == 1
        assert "Estornada" in html and f"{op}, {op_extra}" in html
        assert "CX-CONSULTA-00" in html and pallet["codigo"] in html
    assert "CX-CONSULTA-01" not in busca(numero_op=op, data_inicial="2026-11-27", pagina=2).get_data(as_text=True)
    assert "CX-CONSULTA-02" not in busca(numero_op=op, data_final="2026-11-27", pagina=2).get_data(as_text=True)
    assert busca(data_inicial="2026-11-28", data_final="2026-11-26").status_code == 400
    assert busca(data_inicial="2026-02-30").status_code == 400
    assert busca(numero_op="9999999999").status_code == 400
    vazio = busca(numero_caixa="' OR 1=1 --").get_data(as_text=True)
    assert "Nenhuma caixa encontrada" in vazio
    assert busca().get_data(as_text=True).count("data-floating-url=") <= 25

    with cliente.session_transaction() as sessao:
        sessao["perfil"] = "producao"
    embalagem = cliente.get("/embalagem-secundaria").get_data(as_text=True)
    assert "Consultar caixas" in embalagem and "Últimas caixas formadas" not in embalagem
    assert "CX-CONSULTA-" not in embalagem


def test_identidade_na_busca_e_reconciliacao_legada(ambiente):
    from modules.label_printing.pdf_caixa import identificador_caixa
    from modules.logistica.identidade import associar_caixa_legada

    app, transaction = ambiente
    op = criar_op_pg(transaction, "Galinha Cortada", 24, "Identidade logística")
    with transaction() as conn:
        cursor = conn.cursor()
        caixa = semear_caixa_cortada(cursor, op, "CX-IDENTIDADE-B1", 12)

    def saldos():
        with transaction() as conn:
            cursor = conn.cursor()
            tabelas = ("pa_caixas", "pa_caixa_composicao", "estoque_produto_intermediario",
                       "pallet_caixas_atuais", "expedicoes", "expedicao_itens", "estoque_eventos",
                       "cmv_camadas", "cmv_eventos")
            resultado = []
            for tabela in tabelas:
                cursor.execute(f"SELECT * FROM {tabela} ORDER BY id")
                resultado.append(cursor.fetchall())
            return resultado

    antes = saldos()
    unidade = associar_caixa_legada(caixa, "PCP teste")["unidade"]
    assert saldos() == antes
    cliente = app.test_client()
    codigo_antigo = identificador_caixa(caixa)
    with cliente.session_transaction() as sessao:
        sessao.update(usuario_id=1, nome="PCP teste", perfil="pcp")
    for codigo in (codigo_antigo, unidade["codigo"]):
        resposta = cliente.get(f"/embalagem-secundaria/caixas/codigo/{codigo}")
        assert resposta.status_code == 200
        assert resposta.json.get("caixa_legada_id", resposta.json["id"]) == caixa
        resultados = cliente.get("/expedicao/consultar-caixas", query_string={"numero_caixa": codigo})
        assert resultados.status_code == 200
        assert f'data-floating-url="/embalagem-secundaria/caixas/{caixa}/consulta"' in resultados.get_data(as_text=True)


def test_pdf_pallet_compacto_versionado_e_amostras_sem_escrita(ambiente):
    from io import BytesIO
    from pypdf import PdfReader
    from modules.expedicao.palletizacao import (criar_pallet, encerrar_pallet, listar_eventos_pallet,
                                               reabrir_pallet)
    from modules.label_printing.layout_pdf import AMOSTRAS

    app, _ = ambiente
    pallet = criar_pallet(usuario="Teste", idempotency_key="pallet-pdf-100x50")
    cliente = app.test_client()
    with cliente.session_transaction() as sessao:
        sessao.update(usuario_id=1, nome="Teste", perfil="pcp")
    rota = f"/expedicao/pallets/{pallet['id']}/etiqueta"
    chave = f"pallet_{pallet['id']}_etiqueta_chave"
    antes = listar_eventos_pallet(pallet["id"])
    assert cliente.get("/expedicao/etiquetas-teste").status_code == 200
    for modelo in AMOSTRAS:
        assert cliente.get("/embalagem-secundaria/etiqueta-teste.pdf", query_string={"modelo": modelo}).mimetype == "application/pdf"
    assert listar_eventos_pallet(pallet["id"]) == antes
    for versao, estado in enumerate(("ABERTO", "ENCERRADO", "ABERTO"), 1):
        if versao == 2:
            encerrar_pallet(pallet["id"], usuario="PCP", idempotency_key="pallet-pdf-encerrar")
        elif versao == 3:
            reabrir_pallet(pallet["id"], usuario="Admin", idempotency_key="pallet-pdf-reabrir",
                           justificativa="Retomada autorizada")
        tela = cliente.get(rota)
        assert tela.status_code == 200
        if versao > 1:
            assert "substitua a etiqueta física" in tela.get_data(as_text=True)
        with cliente.session_transaction() as sessao:
            token = sessao[chave]
        dados = {"idempotency_key": token, "formato": "pdf-100x50"}
        if versao > 1:
            assert cliente.post(rota, data=dados).status_code == 302
            dados["justificativa"] = "Segunda via controlada"
        resposta = cliente.post(rota, data=dados)
        assert resposta.status_code == 200 and resposta.mimetype == "application/pdf"
        texto = PdfReader(BytesIO(resposta.data)).pages[0].extract_text()
        assert f"v{versao}" in texto and estado in texto and pallet["codigo"] in texto
    eventos = listar_eventos_pallet(pallet["id"])
    assert sum(evento["tipo_evento"] == "ETIQUETA_PALLET_IMPRESSA" for evento in eventos) == 3


def test_etiqueta_pdf_historica_audita_sem_movimentar_estoque(ambiente):
    from io import BytesIO

    from pypdf import PdfReader

    from modules.label_printing.pdf_caixa import identificador_caixa

    app, transaction = ambiente
    op_id = criar_op_pg(transaction, "Galinha Cortada", 24, "Fixture Etiqueta")
    with transaction() as conn:
        cursor = conn.cursor()
        caixa_id = semear_caixa_cortada(cursor, op_id, "CX-ETIQUETA-HIST", 12)
        outra_id = semear_caixa_cortada(cursor, op_id, "CX-ETIQUETA-ESTORNADA", 12)
        sem_peso = semear_caixa_cortada(cursor, op_id, "CX-ETIQUETA-SEM-PESO", 12)
        cursor.execute("UPDATE pa_caixas SET status='Estornada' WHERE id=%s", (outra_id,))
        cursor.execute("UPDATE pa_caixas SET peso_liquido=NULL WHERE id=%s", (sem_peso,))
        cursor.execute("UPDATE ordens_producao SET status='Encerrada' WHERE id=%s", (op_id,))

    def estado_operacional():
        tabelas = ("ordens_producao", "pa_caixas", "pa_caixa_composicao",
                   "estoque_produto_intermediario", "estoque_eventos", "pa_movimentacoes",
                   "expedicoes", "expedicao_itens", "label_print_jobs")
        with transaction() as conn:
            cursor = conn.cursor()
            resultado = {}
            for tabela in tabelas:
                cursor.execute(f"SELECT * FROM {tabela} ORDER BY id")
                resultado[tabela] = cursor.fetchall()
            return resultado

    antes = estado_operacional()
    cliente = app.test_client()
    rota = f"/embalagem-secundaria/caixas/{caixa_id}/etiqueta.pdf"
    consulta = f"/embalagem-secundaria/caixas/{caixa_id}/consulta"
    dados = {"csrf_token": "etiqueta-e2e"}
    assert cliente.get(consulta).status_code == 302
    assert cliente.post(rota, data=dados).status_code == 302
    with cliente.session_transaction() as sessao:
        sessao.update(usuario_id=1, nome="Operador Etiqueta", perfil="compras",
                      estorno_embalagem_csrf="etiqueta-e2e")
    assert cliente.post(rota, data=dados).status_code == 302
    assert cliente.get(consulta).status_code == 302
    with cliente.session_transaction() as sessao:
        sessao["perfil"] = "qualidade"
    leitura = cliente.get(consulta)
    assert leitura.status_code == 200 and f'action="{rota}"' not in leitura.get_data(as_text=True)
    assert cliente.post(rota, data=dados).status_code == 302
    with cliente.session_transaction() as sessao:
        sessao["perfil"] = "expedicao"
    assert cliente.post(rota).status_code == 403
    detalhes_expedicao = cliente.get(consulta)
    assert detalhes_expedicao.status_code == 200 and f'action="{rota}"' in detalhes_expedicao.get_data(as_text=True)
    with cliente.session_transaction() as sessao:
        sessao["perfil"] = "producao"
    conferencia = cliente.get(f"/embalagem-secundaria?op_id={op_id}&ver_caixas=1")
    assert conferencia.status_code == 200
    assert f'action="{rota}"' in conferencia.get_data(as_text=True)
    assert f'data-floating-url="{consulta}"' in conferencia.get_data(as_text=True)
    codigo = identificador_caixa(caixa_id)
    detalhes = cliente.get(consulta)
    assert detalhes.status_code == 200 and detalhes.headers["X-Floating-Content"] == "1"
    assert "no-store" in detalhes.headers["Cache-Control"]
    html = detalhes.get_data(as_text=True)
    assert codigo in html and "Galinha Cortada" in html and f'action="{rota}"' in html
    estornada = cliente.get(f"/embalagem-secundaria/caixas/{outra_id}/consulta")
    assert estornada.status_code == 200 and "Emissão indisponível" in estornada.get_data(as_text=True)
    assert cliente.get("/embalagem-secundaria/caixas/2147483648/consulta").status_code == 404
    inicial = cliente.post(rota, data=dados)
    assert inicial.status_code == 200 and inicial.mimetype == "application/pdf"
    assert "no-store" in inicial.headers["Cache-Control"]
    assert cliente.post(rota, data=dados).data == inicial.data
    pdf = PdfReader(BytesIO(inicial.data))
    assert len(pdf.pages) == 1
    pagina = pdf.pages[0]
    assert not pagina.images
    assert float(pagina.mediabox.width) == pytest.approx(100 * 72 / 25.4)
    assert float(pagina.mediabox.height) == pytest.approx(50 * 72 / 25.4)
    texto = pagina.extract_text()
    for trecho in (codigo, "Galinha Cortada", f"OP {op_id}", "27/11/2026",
                   "Bandejas/unidades 12", "Peso líquido 10,000 kg", "ABATEDOURO DE AVES SÃO PEDRO"):
        assert trecho in texto
    consulta = cliente.get(f"/embalagem-secundaria/caixas/codigo/{codigo}").json
    assert consulta["id"] == caixa_id and consulta["ops"] == [op_id] and not consulta["inativa"]
    outro_codigo = identificador_caixa(outra_id)
    assert codigo != outro_codigo
    assert cliente.get(f"/embalagem-secundaria/caixas/codigo/{outro_codigo}").json["inativa"]
    for bloqueada in (outra_id, sem_peso):
        assert cliente.post(f"/embalagem-secundaria/caixas/{bloqueada}/etiqueta.pdf", data=dados).status_code == 409
    assert cliente.get("/embalagem-secundaria/caixas/codigo/W2W-TESTE-100X50").status_code == 404
    assert cliente.get("/embalagem-secundaria/etiqueta-teste.pdf").status_code == 200
    assert estado_operacional() == antes
    with transaction() as conn:
        cursor = conn.cursor()
        cursor.execute("""SELECT action, actor FROM label_print_audit_events
            WHERE entity_type='BOX' AND entity_uuid IN (%s,%s,%s) ORDER BY id""",
                       (str(caixa_id), str(outra_id), str(sem_peso)))
        assert [(linha["action"], linha["actor"]) for linha in cursor.fetchall()] == [
            ("PDF_IMPRESSAO_SOLICITADA", "Operador Etiqueta"),
            ("PDF_REIMPRESSAO_SOLICITADA", "Operador Etiqueta"),
        ]


def test_113_caixas_sem_pa_resetam_e_novo_ciclo_encerra(ambiente):
    app, transaction = ambiente
    from flask import session
    from modules.expedicao.services import (
        finalizar_embalagem_secundaria_op, registrar_apontamento_embalagem_primaria,
        registrar_caixas_pa_lote, registrar_saida_pi_por_caixa,
    )
    from modules.producao.planejamento_reversao_op import registrar_previa_reprocessamento
    from modules.producao.reprocessamento_op import executar_reprocessamento_op
    from modules.producao.services import buscar_op_por_id

    op_id = criar_op_pg(transaction, "Galinha Cortada", 1500, "Fixture 93")
    with transaction() as conn:
        cursor = conn.cursor()
        cursor.execute("""INSERT INTO embalagem_primaria_apontamentos (op_id,data_apontamento,sku,quantidade_bandejas)
            VALUES (%s,'2026-11-27','Galinha Cortada',1468) RETURNING id""", (op_id,))
        apontamento_id = cursor.fetchone()["id"]
        cursor.execute("""INSERT INTO estoque_produto_intermediario
            (op_id,tipo,sku,quantidade_bandejas,data_movimentacao,origem,apontamento_origem_id)
            VALUES (%s,'ENTRADA_EMBALAGEM_PRIMARIA','Galinha Cortada',1468,'2026-11-27','Fixture',%s)""",
            (op_id, apontamento_id))
        cursor.execute("""INSERT INTO apontamentos_descartes (op_id,data,setor,categoria,motivo,quantidade,unidade)
            VALUES (%s,'2026-11-27','Embalagem','Descarte','Fixture histórica',44,'aves')""", (op_id,))
        caixas = []
        for indice in range(113):
            bandejas = 10 if indice == 112 else 12
            caixa_id = semear_caixa_cortada(cursor, op_id, f"E2E-{op_id}-C1-{indice}", bandejas)
            caixas.append(caixa_id)
            registrar_saida_pi_por_caixa(cursor, op_id, "Galinha Cortada", bandejas, caixa_id)
        for indice in range(166):
            bandejas = 8 if indice == 165 else 12
            cursor.execute("""INSERT INTO estoque_produto_intermediario
                (op_id,tipo,sku,quantidade_bandejas,data_movimentacao,origem)
                VALUES (%s,'SAIDA_EMBALAGEM_SECUNDARIA','Galinha Cortada',%s,'2026-11-27','Fixture')
                RETURNING id""", (op_id, bandejas))
            origem = cursor.fetchone()["id"]
            cursor.execute("""INSERT INTO estoque_produto_intermediario
                (op_id,tipo,sku,quantidade_bandejas,movimento_origem_id,data_movimentacao,origem)
                VALUES (%s,'ENTRADA_ESTORNO_CAIXA','Galinha Cortada',%s,%s,'2026-11-27','Fixture')""",
                (op_id, bandejas, origem))
    with app.test_request_context("/"):
        session.update(usuario_id=1, nome="Admin E2E", perfil="admin")
        previa = registrar_previa_reprocessamento(op_id, usuario="Admin E2E", perfil="admin")
        resultado = executar_reprocessamento_op(op_id, previa["plano_id"], usuario="Admin E2E",
                                              perfil="admin", motivo="PI incorreto", confirmacao=True)
        assert len(resultado["efeitos"]["pa"]) == 113
        assert not any(item["formacao_origem_id"] for item in resultado["efeitos"]["pa"])
        with transaction() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT count(*) total FROM pa_caixas WHERE id=ANY(%s) AND status='Estornada'", (caixas,))
            assert cursor.fetchone()["total"] == 113
            cursor.execute("SELECT count(*) total FROM estoque_eventos WHERE caixa_id=ANY(%s)", (caixas,))
            assert cursor.fetchone()["total"] == 0
            cursor.execute("""INSERT INTO apontamentos_descartes (op_id,data,setor,categoria,motivo,quantidade,unidade)
                VALUES (%s,'2026-11-27','Embalagem','Descarte','Fixture ciclo 2',44,'aves')""", (op_id,))
        registrar_apontamento_embalagem_primaria(buscar_op_por_id(op_id), 1456)
        for bandejas, quantidade in ((12, 121), (4, 1)):
            codigos = registrar_caixas_pa_lote({
                "op_principal": op_id, "bandejas_principal": str(bandejas),
                "pesos_brutos_lote": "\n".join(["10,5"] * quantidade),
                "idempotency_key": f"C2-{op_id}-{bandejas}",
            })
            assert len(codigos) == quantidade
        assert finalizar_embalagem_secundaria_op(op_id)["sucesso"]
    assert buscar_op_por_id(op_id)["status"] == "Encerrada"


def test_documento_compartilhado_preserva_outra_op_e_cmv(ambiente):
    app, transaction = ambiente
    from flask import session
    from modules.cmv.services import registrar_camada, registrar_saida
    from modules.expedicao.estoque_service import DESTINOS_CONTROLADOS, concluir_romaneio, reservar_itens
    from modules.expedicao.palletizacao import adicionar_caixas, criar_pallet
    from modules.expedicao.services import registrar_apontamento_embalagem_primaria
    from modules.producao.planejamento_reversao_op import registrar_previa_reprocessamento
    from modules.producao.reprocessamento_op import executar_reprocessamento_op
    from modules.producao.services import buscar_op_por_id

    alvo = criar_op_pg(transaction, "Galinha Inteira", 4, "Fixture venda A")
    outra = criar_op_pg(transaction, "Galinha Inteira", 4, "Fixture venda B")
    numero = f"E2E-VENDA-{alvo}"
    with transaction() as conn:
        cursor = conn.cursor()
        cursor.execute("""INSERT INTO clientes (razao_social,tipo_pessoa,status,criado_por,atualizado_por,criado_em,atualizado_em)
            VALUES (%s,'PJ','Ativo','E2E','E2E',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP) RETURNING id""",
            (f"Cliente teste {alvo}",))
        cliente = cursor.fetchone()["id"]
        cursor.execute("""INSERT INTO expedicoes (numero_romaneio,data,tipo_movimentacao,origem,destino,status,cliente_id)
            VALUES (%s,'2026-11-27','VENDA_DIRETA','Abatedouro',%s,'Aberto',%s) RETURNING id""",
            (numero, DESTINOS_CONTROLADOS["VENDA_DIRETA"], cliente))
        romaneio = cursor.fetchone()["id"]
        cursor.execute("SELECT id FROM locais_estoque WHERE nome='Abatedouro' LIMIT 1")
        local = cursor.fetchone()["id"]

    with app.test_request_context("/"):
        session.update(usuario_id=1, nome="Admin E2E", perfil="admin")
        caixa_a, caixa_b = [registrar_apontamento_embalagem_primaria(
            buscar_op_por_id(op_id), None, pacotes_1_ave=4,
        )["posicao_ids"][0] for op_id in (alvo, outra)]
        pallet = criar_pallet(usuario="Admin E2E", idempotency_key=f"P-{alvo}", localizacao_atual_id=local)
        adicionar_caixas(pallet["id"], [caixa_a], usuario="Admin E2E", idempotency_key=f"PA-{alvo}")
        reservar_itens(romaneio, [caixa_a], {caixa_a: 2}, pallet_origem_id=pallet["id"],
                       usuario="Admin E2E", idempotency_key=f"RESERVA-{alvo}")
        reservar_itens(romaneio, [caixa_b], {caixa_b: 2})
        with transaction() as conn:
            cursor = conn.cursor()
            cursor.execute("""INSERT INTO pedidos_venda (numero,cliente_id,cliente_snapshot,destino,data_pedido,
                responsavel,status,forma_pagamento,condicao_pagamento,criado_por,atualizado_por,criado_em,atualizado_em)
                VALUES (%s,%s,'{}','Teste','2026-11-27','E2E','CONFIRMADO','PIX','A_VISTA',
                    'E2E','E2E',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP) RETURNING id""", (numero, cliente))
            pedido_id = cursor.fetchone()["id"]
            cursor.execute("""INSERT INTO pedido_venda_itens (pedido_id,sku,produto_snapshot,quantidade_negociada_mil,
                unidade_comercial,preco_unitario_centavos,valor_bruto_centavos,valor_liquido_centavos,criado_em)
                VALUES (%s,'Galinha Inteira','{}',4000,'PACOTE',1000,4000,4000,CURRENT_TIMESTAMP) RETURNING id""",
                (pedido_id,))
            pedido_item_id = cursor.fetchone()["id"]
            cursor.execute("UPDATE expedicoes SET pedido_venda_id=%s WHERE id=%s", (pedido_id, romaneio))
            cursor.execute("UPDATE expedicao_itens SET pedido_item_id=%s WHERE expedicao_id=%s", (pedido_item_id, romaneio))
        concluir_romaneio(romaneio)
        with transaction() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT id,caixa_id FROM expedicao_itens WHERE expedicao_id=%s ORDER BY caixa_id", (romaneio,))
            itens = {item["caixa_id"]: item["id"] for item in cursor.fetchall()}
        produto = f"Galinha Inteira E2E {alvo}"
        for posicao, op_id, custo in ((caixa_a, alvo, 8), (caixa_b, outra, 13)):
            registrar_camada(produto=produto, unidade="PACOTE", data_entrada="2026-11-27",
                             quantidade=2, custo_unitario=custo, origem_tipo="OP", origem_id=str(op_id),
                             op_id=op_id, idempotency_key=f"CAMADA-{op_id}")
            registrar_saida(produto=produto, unidade="PACOTE", data_evento="2026-11-27", documento=numero,
                            quantidade=2, origem_tipo="EXPEDICAO_ITEM", origem_id=str(itens[posicao]),
                            idempotency_key=f"VENDA-{op_id}")
        previa = registrar_previa_reprocessamento(alvo, usuario="Admin E2E", perfil="admin")
        def estado():
            with transaction() as conn:
                cursor = conn.cursor()
                consultas = [
                    ("SELECT * FROM pa_caixas WHERE id=ANY(%s) ORDER BY id", ([caixa_a, caixa_b],)),
                    ("SELECT * FROM expedicao_itens WHERE expedicao_id=%s ORDER BY id", (romaneio,)),
                    ("SELECT * FROM cmv_eventos WHERE documento=%s ORDER BY id", (numero,)),
                    ("SELECT * FROM cmv_camadas WHERE produto=%s ORDER BY id", (produto,)),
                    ("SELECT * FROM op_ciclos WHERE op_id=ANY(%s) ORDER BY id", ([alvo, outra],)),
                    ("SELECT * FROM pedido_venda_atendimentos WHERE expedicao_id=%s ORDER BY expedicao_item_id", (romaneio,)),
                    ("SELECT * FROM estoque_produto_intermediario WHERE op_id=ANY(%s) ORDER BY id", ([alvo, outra],)),
                    ("SELECT * FROM estoque_eventos WHERE caixa_id=ANY(%s) ORDER BY id", ([caixa_a, caixa_b],)),
                    ("SELECT * FROM op_operacoes_auditoria WHERE op_id=ANY(%s) ORDER BY id", ([alvo, outra],)),
                    ("SELECT * FROM pallet_caixas_atuais WHERE pallet_id=%s ORDER BY id", (pallet["id"],)),
                    ("SELECT * FROM pallet_caixa_eventos WHERE pallet_id=%s ORDER BY id", (pallet["id"],)),
                    ("SELECT * FROM pedido_venda_eventos WHERE pedido_id=%s ORDER BY id", (pedido_id,)),
                    ("SELECT * FROM ordens_producao WHERE id=ANY(%s) ORDER BY id", ([alvo, outra],)),
                    ("SELECT * FROM op_ciclo_registros_invalidados WHERE ciclo_id=%s ORDER BY tabela,registro_id",
                     (previa["snapshot"]["ciclo"]["id"],)),
                ]
                dados = []
                for sql, params in consultas:
                    cursor.execute(sql, params)
                    dados.append([dict(linha) for linha in cursor.fetchall()])
                return dados
        antes = estado()
        args = dict(usuario="Admin E2E", perfil="admin", motivo="Corrigir a OP alvo", confirmacao=True)
        for etapa in ("apos_venda", "apos_expedicao", "apos_pa", "apos_caixas", "apos_pi",
                      "apos_invalidar_ciclo", "antes_novo_ciclo"):
            def falhar(atual):
                if atual == etapa:
                    raise RuntimeError(atual)
            with pytest.raises(RuntimeError, match=etapa):
                executar_reprocessamento_op(alvo, previa["plano_id"], checkpoint=falhar, **args)
            assert estado() == antes
        resultado = executar_reprocessamento_op(alvo, previa["plano_id"], **args)
        assert resultado["ciclo_atual"] == 2
        depois = estado()
        assert depois[0][1] == antes[0][1]
        assert next(i for i in depois[1] if i["caixa_id"] == caixa_b) == next(
            i for i in antes[1] if i["caixa_id"] == caixa_b
        )
        assert next(i for i in depois[1] if i["caixa_id"] == caixa_a)["ativo"] == 0
        assert depois[2][:2] == antes[2]
        assert len(depois[2]) == 3 and depois[2][-1]["custo_total"] == -16
        assert depois[3][1] == antes[3][1]
        assert depois[3][0]["status"] == "INVALIDADA_REPROCESSAMENTO"
        assert depois[4][1] == antes[4][1]
        assert depois[5][0]["status"] == "ESTORNADO"
        assert depois[5][1] == antes[5][1]
        assert depois[9] == []
        assert depois[12][1] == antes[12][1]
        assert executar_reprocessamento_op(alvo, previa["plano_id"], **args) == resultado
        assert estado() == depois
        novo = registrar_apontamento_embalagem_primaria(buscar_op_por_id(alvo), None, pacotes_2_aves=2)
        assert "-C2-" in novo["codigos_lote"][0]
        assert buscar_op_por_id(alvo)["status"] == "Encerrada"
    with transaction() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT status FROM expedicoes WHERE id=%s", (romaneio,))
        assert cursor.fetchone()["status"] == "Concluído"


@pytest.mark.parametrize(("referencia", "itens_alvo", "compartilhados"), [(123, 8, 3), (124, 7, 5)])
def test_simulacao_romaneios_historicos(ambiente, referencia, itens_alvo, compartilhados):
    app, transaction = ambiente
    from flask import session
    from modules.expedicao.estoque_service import DESTINOS_CONTROLADOS, concluir_romaneio, reservar_itens
    from modules.expedicao.services import registrar_apontamento_embalagem_primaria
    from modules.producao.planejamento_reversao_op import registrar_previa_reprocessamento
    from modules.producao.reprocessamento_op import executar_reprocessamento_op
    from modules.producao.services import buscar_op_por_id

    alvo = criar_op_pg(transaction, "Galinha Inteira", itens_alvo, f"Simulação {referencia}")
    outra = criar_op_pg(transaction, "Galinha Inteira", compartilhados, "Outra OP")
    with app.test_request_context("/"):
        session.update(usuario_id=1, nome="Admin E2E", perfil="admin")
        caixas = [registrar_apontamento_embalagem_primaria(
            buscar_op_por_id(op_id), None, pacotes_1_ave=aves,
        )["posicao_ids"][0] for op_id, aves in ((alvo, itens_alvo), (outra, compartilhados))]
        with transaction() as conn:
            cursor = conn.cursor()
            cursor.execute("""INSERT INTO clientes (razao_social,tipo_pessoa,status,criado_por,atualizado_por,criado_em,atualizado_em)
                VALUES (%s,'PJ','Ativo','E2E','E2E',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP) RETURNING id""",
                (f"Cliente simulação {referencia}",))
            cliente = cursor.fetchone()["id"]
        documentos = []
        for indice in range(itens_alvo):
            with transaction() as conn:
                cursor = conn.cursor()
                cursor.execute("""INSERT INTO expedicoes (numero_romaneio,data,tipo_movimentacao,origem,destino,status,cliente_id)
                    VALUES (%s,'2026-11-27','VENDA_DIRETA','Abatedouro',%s,'Aberto',%s) RETURNING id""",
                    (f"E2E-{referencia}-{alvo}-{indice}", DESTINOS_CONTROLADOS["VENDA_DIRETA"], cliente))
                documento = cursor.fetchone()["id"]
                documentos.append(documento)
            selecionadas = caixas if indice < compartilhados else caixas[:1]
            reservar_itens(documento, selecionadas, dict.fromkeys(selecionadas, 1))
            concluir_romaneio(documento)
        previa = registrar_previa_reprocessamento(alvo, usuario="Admin E2E", perfil="admin")
        assert previa["snapshot"]["executavel"], previa["snapshot"]["impedimentos"]
        assert sum(bool(doc["itens_ativos_fora_op"]) for doc in previa["snapshot"]["documentos"]) == compartilhados
        resultado = executar_reprocessamento_op(
            alvo, previa["plano_id"], usuario="Admin E2E", perfil="admin",
            motivo=f"Simular reprocessamento da OP {referencia}", confirmacao=True,
        )
        assert len(resultado["efeitos"]["expedicao"]) == itens_alvo
        with transaction() as conn:
            cursor = conn.cursor()
            cursor.execute("""SELECT caixa_id,ativo,COUNT(*) total FROM expedicao_itens
                WHERE expedicao_id=ANY(%s) GROUP BY caixa_id,ativo ORDER BY caixa_id""", (documentos,))
            assert [(item["caixa_id"], item["ativo"], item["total"]) for item in cursor.fetchall()] == [
                (caixas[0], 0, itens_alvo), (caixas[1], 1, compartilhados),
            ]
            cursor.execute("""SELECT caixa_id,COUNT(*) total FROM estoque_eventos
                WHERE expedicao_id=ANY(%s) AND acao='ESTORNO_ROMANEIO'
                  AND evento_origem_id IS NOT NULL GROUP BY caixa_id""", (documentos,))
            assert [dict(item) for item in cursor.fetchall()] == [{"caixa_id": caixas[0], "total": itens_alvo}]
        assert buscar_op_por_id(outra)["status"] == "Encerrada"
