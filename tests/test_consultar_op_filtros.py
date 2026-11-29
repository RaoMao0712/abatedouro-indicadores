import re
import sqlite3
from html import unescape
from pathlib import Path

from flask import Flask
import pytest

from modules.producao import repositories, routes


@pytest.fixture
def consulta(tmp_path, monkeypatch):
    banco = tmp_path / "consulta-op.db"

    def conectar():
        conexao = sqlite3.connect(banco)
        conexao.row_factory = sqlite3.Row
        return conexao

    with conectar() as conexao:
        conexao.executescript("""
            CREATE TABLE parceiros (id INTEGER PRIMARY KEY, razao_social TEXT, nome_fantasia TEXT);
            CREATE TABLE ordens_producao (
                id INTEGER PRIMARY KEY, data TEXT, sku TEXT, fornecedor TEXT,
                fornecedor_parceiro_id INTEGER, status TEXT
            );
            INSERT INTO parceiros VALUES (6, 'Fazenda São Pedro', 'São Pedro Km 30');
            INSERT INTO parceiros VALUES (7, 'Outra Fazenda', NULL);
            INSERT INTO ordens_producao VALUES
                (142, '2026-11-02', 'Galinha Cortada', 'Fazenda São Pedro', 6, 'Aberta'),
                (143, '2026-11-02', 'Galinha Inteira', 'SAO PEDRO KM 30', NULL, 'Aberta'),
                (144, '2026-11-01', 'Galinha Cortada', 'Fornecedor Legado', NULL, 'Estornado'),
                (145, '2026-11-30', 'Galinha Inteira', 'Fornecedor Legado', NULL, 'Estornada'),
                (146, '2026-12-01', 'Galinha Cortada', 'Outra Fazenda', 7, 'Encerrada'),
                (147, '2026-10-31', 'Galinha Cortada', 'Outra Fazenda', 7, 'Aberta');
        """)
        conexao.executemany(
            "INSERT INTO ordens_producao VALUES (?, '2026-10-01', 'Galinha Cortada', 'Outra Fazenda', 7, 'Encerrada')",
            [(numero,) for numero in range(1, 31)],
        )
    monkeypatch.setattr(repositories, "conectar", conectar)
    app = Flask(__name__, template_folder=str(Path(__file__).resolve().parents[1] / "templates"))
    app.config.update(TESTING=True, SECRET_KEY="teste")
    app.jinja_env.filters["br_numero"] = lambda valor, casas=2: str(valor)
    app.url_build_error_handlers.append(lambda error, endpoint, values: "#")
    routes.register_producao_routes(app)
    cliente = app.test_client()
    with cliente.session_transaction() as sessao:
        sessao.update(usuario_id=1, perfil="pcp", nome="PCP")
    return cliente


def _pagina(cliente, **filtros):
    resposta = cliente.get("/consultar-op", query_string=filtros)
    assert resposta.status_code == 200
    return resposta.get_data(as_text=True)


def _ids(html):
    return [int(numero) for numero in re.findall(r'aria-label="Consultar OP (\d+)"', html)]


@pytest.mark.parametrize(("filtros", "esperado"), [
    ({"numero_op": "142"}, [142]),
    ({"numero_op": "OP 142", "data_inicio": "inválida", "status": "Estornada", "fornecedor": "7"}, [142]),
    ({"data_inicio": "2026-11-30"}, [146, 145]),
    ({"data_fim": "2026-10-31", "status": "Aberta"}, [147]),
    ({"data_inicio": "2026-11-01", "data_fim": "2026-11-30"}, [145, 143, 142, 144]),
    ({"fornecedor": "6"}, [143, 142]),
    ({"status": "Estornada"}, [145, 144]),
    ({"status": "Estornado"}, [145, 144]),
    ({"fornecedor": "6", "status": "Encerrada"}, []),
    ({"fornecedor": "6", "data_inicio": "2026-11-02", "data_fim": "2026-11-02"}, [143, 142]),
    ({"fornecedor": "6", "status": "Aberta", "data_inicio": "2026-11-01", "data_fim": "2026-11-30"}, [143, 142]),
    ({"fornecedor": "legado:fornecedor legado"}, [145, 144]),
    ({"numero_op": "99999"}, []),
])
def test_consulta_filtra_no_banco(consulta, filtros, esperado):
    assert _ids(_pagina(consulta, **filtros)) == esperado


def test_resultados_paginados_e_ordenados(consulta):
    pagina = _pagina(consulta)
    assert _ids(pagina) == [146, 145, 143, 142, 144, 147, *range(30, 11, -1)]
    assert "36 resultados encontrados" in pagina
    assert "Página 1 de 2" in pagina
    assert "Página 2 de 2" in _pagina(consulta, pagina=2)
    assert _ids(_pagina(consulta, pagina=2)) == list(range(11, 0, -1))
    assert _ids(_pagina(consulta, data_fim="2026-10-01")) == list(range(30, 5, -1))
    filtrada = _pagina(consulta, fornecedor=7, status="Encerrada", pagina=2)
    assert "fornecedor=7&amp;status=Encerrada" in filtrada
    assert "pagina=2" in unescape(filtrada)


def test_opcoes_sem_fornecedores_duplicados_e_validacao(consulta):
    pagina = _pagina(consulta, fornecedor=6)
    assert len(re.findall(r'>São Pedro Km 30</option>', pagina)) == 1
    assert "SAO PEDRO KM 30</option>" not in pagina
    assert "A data inicial deve ser igual ou anterior" in _pagina(
        consulta, data_inicio="2026-11-30", data_fim="2026-11-01",
    )
    assert "Informe datas válidas" in _pagina(consulta, data_inicio="2026-02-30")
    assert "Nenhuma OP encontrada com esse número" in _pagina(consulta, numero_op="99999")
    assert "Informe um número de OP válido" in _pagina(consulta, numero_op="2147483648")
