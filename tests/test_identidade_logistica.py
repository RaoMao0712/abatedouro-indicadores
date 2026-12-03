import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from uuid import uuid4

import pytest

from database import connection
from modules.label_printing import pdf_caixa, services as etiquetas
from modules.logistica import identidade


@pytest.fixture(params=["sqlite", "postgres"])
def banco(request, tmp_path, monkeypatch):
    dsn = os.getenv("PG_IDENTIDADE_TEST_DSN") if request.param == "postgres" else None
    if request.param == "postgres" and not dsn:
        pytest.skip("PostgreSQL descartável não configurado")
    if dsn:
        from urllib.parse import urlsplit
        import psycopg2
        from psycopg2.extras import RealDictConnection

        destino = urlsplit(dsn)
        assert destino.hostname == "127.0.0.1" and destino.path == "/w2w_identidade_teste"
        schema = "teste_" + uuid4().hex

        def conectar():
            return psycopg2.connect(dsn, connection_factory=RealDictConnection, options=f"-c search_path={schema}")

        with conectar() as conn:
            with conn.cursor() as cursor:
                cursor.execute(f"CREATE SCHEMA {schema}")
        conn.close()
    else:
        def conectar():
            conn = sqlite3.connect(tmp_path / "identidade.db")
            conn.row_factory = sqlite3.Row
            return conn

    @contextmanager
    def transaction():
        conn = conectar()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    monkeypatch.setattr(connection, "DATABASE_URL", dsn)
    monkeypatch.setattr(identidade, "DATABASE_URL", dsn)
    monkeypatch.setattr(etiquetas, "DATABASE_URL", dsn)
    monkeypatch.setattr(identidade, "transaction", transaction)
    monkeypatch.setattr(pdf_caixa, "transaction", transaction)
    with transaction() as conn:
        cursor = conn.cursor()
        cursor.execute("CREATE TABLE ordens_producao(id INTEGER PRIMARY KEY, status TEXT)")
        cursor.execute("""CREATE TABLE pa_caixas(id INTEGER PRIMARY KEY, codigo_caixa TEXT UNIQUE, sku TEXT,
            unidade_estoque TEXT, status TEXT, origem TEXT, data_fabricacao TEXT, peso_liquido REAL,
            quantidade_bandejas INTEGER)""")
        cursor.execute("CREATE TABLE pa_caixa_composicao(caixa_id INTEGER, op_id INTEGER)")
        cursor.execute("INSERT INTO ordens_producao VALUES (1,'Encerrada')")
        cursor.execute("""INSERT INTO pa_caixas VALUES
            (1,'CX-A','Galinha Cortada','CAIXA','Em estoque','Embalagem Secundaria','2026-12-03',12,25),
            (2,'GI-V2','Galinha Inteira','PACOTE','Em estoque','Embalagem Primaria','2026-12-03',NULL,NULL),
            (3,'CX-SEM-OP','Galinha Cortada','CAIXA','Histórica','Embalagem Secundaria','2026-12-03',NULL,9),
            (4,'CX-ESTORNADA','Galinha Cortada','CAIXA','Estornada','Embalagem Secundaria','2026-12-03',9,20),
            (5,'CX-INVALIDADA','Galinha Cortada','CAIXA','Invalidada','Embalagem Secundaria','2026-12-03',9,20),
            (6,'CX-000000001','Galinha Cortada','CAIXA','Em estoque','Embalagem Secundaria','2026-12-03',9,20)
        """)
        cursor.execute("INSERT INTO pa_caixa_composicao VALUES (1,1),(2,1),(4,1),(5,1),(6,1)")
    identidade.migrar_identidade_logistica()
    identidade.migrar_identidade_logistica()
    yield transaction


def _ler(banco, sql):
    with banco() as conn:
        cursor = conn.cursor()
        cursor.execute(sql)
        return [dict(row) for row in cursor.fetchall()]


def test_ciclo_preserva_codigo_anterior_e_valida_versao(banco):
    recipiente = identidade.criar_unidade("Recipiente", "RECIPIENTE", "Teste")
    primeiro = identidade.criar_unidade("Acondicionamento", "CICLO", "Teste", recipiente_id=recipiente["id"])
    with pytest.raises(ValueError, match="ciclo ativo"):
        identidade.criar_unidade("Acondicionamento", "CICLO", "Teste", recipiente_id=recipiente["id"])
    with pytest.raises(ValueError, match="ciclo ativo"):
        identidade.encerrar_unidade(recipiente["id"], 1, "Teste", "Fim")
    identidade.encerrar_unidade(primeiro["id"], 1, "Teste", "Liberação do recipiente")
    with pytest.raises(ValueError, match="versão"):
        identidade.encerrar_unidade(primeiro["id"], 1, "Teste", "Repetição")
    segundo = identidade.criar_unidade("Acondicionamento", "CICLO", "Teste", recipiente_id=recipiente["id"])
    assert primeiro["codigo"] != segundo["codigo"]
    assert identidade.resolver_identidade(primeiro["codigo"])["inativa"]
    assert identidade.resolver_identidade(segundo["codigo"])["id"] == segundo["id"]
    assert len(_ler(banco, "SELECT * FROM unidade_logistica_eventos")) == 4


def test_associacao_concorrente_preserva_legado_e_saldos(banco):
    tabelas = ("pa_caixas", "pa_caixa_composicao", "ordens_producao")
    antes = [_ler(banco, f"SELECT * FROM {tabela} ORDER BY 1") for tabela in tabelas]
    etiqueta = identidade.resolver_identidade("CX-000000001")
    assert etiqueta["id"] == 1
    with ThreadPoolExecutor(max_workers=4) as pool:
        unidades = list(pool.map(lambda _: identidade.associar_caixa_legada(1, "Teste")["unidade"], range(4)))
    assert len({unidade["id"] for unidade in unidades}) == 1
    assert identidade.resolver_identidade("CX-000000001") == etiqueta
    for caixa_id, esperado in [(2, "POSICAO_PACOTE"), (3, "HISTORICO_INCOMPLETO"),
                              (4, "LEGADO_INATIVO"), (5, "LEGADO_INATIVO"), (6, "CODIGO_AMBIGUO")]:
        assert identidade.diagnosticar_caixa_legada(caixa_id) == esperado
        for _ in range(2):
            assert identidade.associar_caixa_legada(caixa_id, "Teste") == {
                "unidade": None, "classificacao": esperado,
            }
    assert antes == [_ler(banco, f"SELECT * FROM {tabela} ORDER BY 1") for tabela in tabelas]
    assert len(_ler(banco, "SELECT * FROM unidade_logistica_eventos")) == 6
    with banco() as conn:
        conn.cursor().execute("UPDATE pa_caixas SET status='Invalidada' WHERE id=1")
    assert identidade.resolver_identidade(unidades[0]["codigo"])["inativa"]


def test_falha_auditoria_reverte_identidade(banco, monkeypatch):
    def falhar(*args, **kwargs):
        raise RuntimeError("falha injetada")

    monkeypatch.setattr(identidade, "_evento", falhar)
    with pytest.raises(RuntimeError, match="injetada"):
        identidade.associar_caixa_legada(1, "Teste")
    assert not _ler(banco, "SELECT * FROM unidades_logisticas")
    assert not _ler(banco, "SELECT * FROM unidade_logistica_eventos")
