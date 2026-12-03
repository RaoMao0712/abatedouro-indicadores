"""Rotas de Expedicao, Embalagem e estoques PI/PA."""

from datetime import datetime
from decimal import Decimal
import secrets
import uuid

from flask import abort, flash, jsonify, redirect, render_template, request, send_file, session, url_for
from io import BytesIO

from config import EMPRESA_EMITENTE, ESTABELECIMENTO_DOCUMENTO, IDENTIFICACAO_TECNOLOGIA
from database import conectar, q, transaction
from modules.auth.decorators import perfil_permitido
from modules.logistica.identidade import resolver_identidade
from modules.producao.services import buscar_op_por_id
from modules.producao.skus_legados import SKU_GALINHA_INTEIRA, validar_sku_operacional
from modules.producao.operacoes_op import (
    estornar_op_integral,
    preflight_operacao_op,
    reverter_apontamento_embalagem_primaria,
    preflight_retomada_embalagem_secundaria,
    retomar_embalagem_secundaria,
)

from .services import (
    BANDEJAS_POR_CAIXA,
    buscar_apontamento_embalagem_primaria_por_op,
    buscar_apontamentos_embalagem_primaria,
    buscar_caixas_pa,
    buscar_caixas_disponiveis_transferencia,
    buscar_expedicao_por_id,
    buscar_expedicoes,
    buscar_itens_expedicao,
    buscar_movimentacoes_estoque_pi,
    buscar_ops_com_saldo_pi,
    buscar_ops_para_embalagem_primaria,
    buscar_saldo_pa_por_local,
    buscar_saldos_estoque_pi,
    calcular_resumo_expedicao,
    calcular_resumo_estoques_pi_pa,
    calcular_resumo_itens_expedicao,
    calcular_resumo_mz,
    configurar_integracoes,
    finalizar_embalagem_secundaria_op,
    montar_contexto_estoque_produtos,
    paginar_expedicoes,
    registrar_apontamento_embalagem_primaria,
    registrar_caixa_pa_manual,
    registrar_caixas_pa_lote,
    salvar_romaneio_expedicao,
)
from .estornos_embalagem import (
    estornar_caixa_embalagem_secundaria,
    estornar_caixas_embalagem_secundaria_em_lote,
    funcionalidade_estorno_habilitada,
)
from .conferencia_embalagem import confirmar_conferencia_op, obter_conferencia_op
from .consulta_caixas import CAMPOS_CONSULTA_CAIXAS, pesquisar_caixas
from .encerramento_op import (
    contexto_aprovacao_encerramento, listar_ops_aguardando_encerramento, preflight_encerramento_op,
)
from .elegibilidade import avaliar_elegibilidade_expedicao
from .relatorio_conferencia_embalagem import gerar_relatorio_conferencia_embalagem_pdf
from .estoque_service import (
    DESTINOS_CONTROLADOS,
    TIPOS_ROMANEIO,
    TIPOS_SAIDA,
    bloquear_produto,
    atualizar_reserva_quantitativa,
    buscar_caixas_elegiveis_op,
    buscar_caixas_por_op_e_peso,
    buscar_estoque_operacional,
    buscar_historico_estoque,
    buscar_modalidades_controle_op,
    buscar_op_para_romaneio,
    buscar_saldos_quantitativos_op,
    cancelar_romaneio,
    concluir_romaneio,
    destinar_produto,
    editar_romaneio_aberto,
    estornar_romaneio,
    formatar_data_hora_emissao_manaus,
    formatar_data_brasileira,
    formatar_documento_brasileiro,
    obter_marco_zero,
    registrar_emissao_romaneio,
    registrar_itens_historicos,
    remover_item_reservado,
    remover_itens_reservados_op,
    reservar_itens,
)
from modules.qualidade.produtos_nao_conformes import listar_locais_segregacao, MOTIVOS
from modules.qualidade.liberacoes import (
    inventario_legado_fisico,
    remover_reserva_operacional, reservar_operacional,
    saldos_legados_operacionais,
)
from modules.label_printing.services import (
    buscar_caixa_etiqueta_cursor, caixa_etiqueta_inativa, listar_jobs_caixas, solicitar_reimpressao,
)
from modules.label_printing.pdf_caixa import (
    gerar_etiqueta_teste, identificador_caixa, solicitar_pdf_caixa,
)
from modules.label_printing.layout_pdf import AMOSTRAS, gerar_amostra
from modules.parceiros.services import (
    PAPEL_CLIENTE, listar_clientes_ativos, listar_parceiros_por_papel,
)
from .relatorio_entregas import gerar_relatorio_entregas_pdf
from .palletizacao import (
    adicionar_caixas,
    palletizar_quantidade_pacote,
    buscar_pallet_por_codigo,
    consultar_pallet,
    criar_pallet,
    listar_caixas_disponiveis_palletizacao,
    listar_eventos_pallet,
    listar_historico_logistico,
    listar_locais_pallet,
    listar_locais_estoque_admin,
    salvar_local_estoque,
    alternar_local_estoque,
    listar_pallets,
    listar_pallets_destino,
    remover_caixas,
    reservar_pallet_no_romaneio,
    resumo_pallet_para_romaneio,
    resumo_organizacao_op,
    resumo_pallets,
    transferir_caixas,
    mover_pallet,
    encerrar_pallet,
    reabrir_pallet,
    cancelar_pallet,
    agrupar_pallets,
    desagrupar_pallet,
    validar_organizacao_para_encerramento,
    visao_estoque_por_pallet,
    estado_etiqueta_pallet,
    registrar_impressao_etiqueta,
)
from .etiqueta_pallet import gerar_pdf_pallet, montar_etiqueta


def listar_clientes(*, somente_ativos=True):
    """Alias transitório para testes/extensões; a fonte continua sendo Parceiros."""
    return (listar_clientes_ativos() if somente_ativos else
            listar_parceiros_por_papel(PAPEL_CLIENTE, somente_ativos=False))


def _csrf_estorno_valido():
    informado = str(request.form.get("csrf_token") or "")
    esperado = str(session.get("estorno_embalagem_csrf") or "")
    return bool(informado and esperado and secrets.compare_digest(informado, esperado))


def _schema_palletizacao_ausente(erro):
    texto = str(erro).casefold()
    return "pallet_caixas_atuais" in texto and (
        "no such table" in texto or "does not exist" in texto
    )


def _validar_organizacao_encerramento(op_id, **dados):
    try:
        return validar_organizacao_para_encerramento(op_id, **dados)
    except Exception as erro:
        if _schema_palletizacao_ausente(erro):
            return None
        raise


def _pallets_ativos_organizacao():
    try:
        return [item for item in listar_pallets()
                if item["status"] not in {"ENCERRADO", "CANCELADO"}]
    except Exception as erro:
        if _schema_palletizacao_ausente(erro) or "no such table: pallets" in str(erro).casefold():
            return []
        raise


from .consolidado_estoque import ROTULOS_SITUACOES, consolidar_estoque_camara
from .relatorio_estoque import gerar_relatorio_estoque_pdf
from .relatorio_nc_pdf import gerar_relatorio_nc_pdf
from .relatorio_nc_service import (
    consolidar_selecao, emitir_relatorio_nc, listar_relatorios_nc,
    listar_saldos_nc, obter_relatorio_nc,
)
from modules.pedidos_venda.services import plano_romaneio


def _itens_nc_caixas(form):
    itens = []
    for caixa_id in form.getlist("nc_caixa_id"):
        prefixo = f"nc_{caixa_id}_"
        itens.append({
            "caixa_id": caixa_id,
            "lote": form.get(prefixo + "lote"),
            "apresentacao": form.get(prefixo + "apresentacao"),
            "quantidade": form.get(prefixo + "quantidade"),
            "peso": form.get(prefixo + "peso"),
            "unidade": form.get(prefixo + "unidade"),
            "motivo": form.get(prefixo + "motivo"),
            "descricao": form.get(prefixo + "descricao"),
            "local_estoque_id": form.get(prefixo + "local"),
            "observacoes": form.get(prefixo + "observacoes"),
        })
    return itens


def _itens_nc_galinha_inteira(form):
    itens = []
    for apresentacao in ("V1", "V2"):
        if form.get(f"nc_{apresentacao}_ativo"):
            prefixo = f"nc_{apresentacao}_"
            itens.append({
                "apresentacao": apresentacao,
                "motivo": form.get(prefixo + "motivo"),
                "descricao": form.get(prefixo + "descricao"),
                "local_estoque_id": form.get(prefixo + "local"),
                "observacoes": form.get(prefixo + "observacoes"),
            })
    return itens


def alinhar_resumo_ao_consolidado(resumo, consolidado, saldos_legados):
    """Faz os cards consumirem a mesma fotografia física do consolidado por produto."""
    resumo = dict(resumo)
    campos = {
        "unidades_fisicas": ("total_fisico", None),
        "unidades_disponiveis": ("disponivel", None),
        "unidades_reservadas": ("reservado", None),
        "unidades_bloqueadas": ("nao_conforme_bloqueado", None),
        "unidades_reprocessamento": ("reprocessamento", None),
        "unidades_outras_condicoes": ("aguardando_liberacao", None),
        "peso_fisico": ("total_fisico", "peso_kg"),
        "peso_disponivel": ("disponivel", "peso_kg"),
        "peso_reservado": ("reservado", "peso_kg"),
        "peso_bloqueado": ("nao_conforme_bloqueado", "peso_kg"),
        "peso_reprocessamento": ("reprocessamento", "peso_kg"),
        "peso_outras_condicoes": ("aguardando_liberacao", "peso_kg"),
    }
    for campo, (situacao, unidade_fixa) in campos.items():
        total = Decimal("0")
        for grupo in consolidado.get("grupos", []):
            quantidades = (
                grupo.get("total_fisico", {}) if situacao == "total_fisico"
                else grupo.get("situacoes", {}).get(situacao, {}).get("quantidades", {})
            )
            unidade = unidade_fixa
            if unidade is None:
                unidade = "caixas" if "caixas" in quantidades else "pacotes"
            total += Decimal(str(quantidades.get(unidade, 0) or 0))
        resumo[campo] = float(total)
    situacoes_cards = {
        "quantidades_fisicas": "total_fisico",
        "quantidades_disponiveis": "disponivel",
        "quantidades_reservadas": "reservado",
        "quantidades_bloqueadas": "nao_conforme_bloqueado",
        "quantidades_reprocessamento": "reprocessamento",
        "quantidades_outras_condicoes": "aguardando_liberacao",
    }
    for campo, situacao in situacoes_cards.items():
        totais = {unidade: Decimal("0") for unidade in (
            "caixas", "bandejas", "pacotes", "galinhas", "peso_kg",
        )}
        for grupo in consolidado.get("grupos", []):
            quantidades = (
                grupo.get("total_fisico", {}) if situacao == "total_fisico"
                else grupo.get("situacoes", {}).get(situacao, {}).get("quantidades", {})
            )
            for unidade in totais:
                totais[unidade] += Decimal(str(quantidades.get(unidade, 0) or 0))
        resumo[campo] = {unidade: float(valor) for unidade, valor in totais.items()}
    resumo["bandejas_legado"] = float(sum(
        Decimal(str(grupo.get("total_fisico", {}).get("bandejas", 0) or 0))
        for grupo in consolidado.get("grupos", [])
    ))
    resumo["peso_legado_disponivel"] = float(sum(
        Decimal(int(item["saldo_operacional_g"] or 0)) / Decimal(1000)
        for item in saldos_legados
    ))
    return resumo


def register_expedicao_routes(app, integracoes=None):
    integracoes = integracoes or {}
    configurar_integracoes(criar_banco=integracoes.get("criar_banco"))

    @app.route("/cadastros/locais-estoque", methods=["GET", "POST"])
    @perfil_permitido("admin", "pcp", "gerencia")
    def locais_estoque_cadastro():
        try:
            if request.method == "POST":
                salvar_local_estoque(local_id=request.form.get("local_id") or None,
                    nome=request.form.get("nome"), descricao=request.form.get("descricao"),
                    tipo=request.form.get("tipo") or "interno", ativo=request.form.get("ativo") or "Nao")
                flash("Local de estoque salvo com sucesso.")
                return redirect(url_for("locais_estoque_cadastro"))
            return render_template("locais_estoque.html", locais=listar_locais_estoque_admin())
        except (TypeError, ValueError) as erro:
            flash(str(erro)); return redirect(url_for("locais_estoque_cadastro"))

    @app.post("/cadastros/locais-estoque/<int:local_id>/status")
    @perfil_permitido("admin", "pcp", "gerencia")
    def alternar_local_estoque_cadastro(local_id):
        try:
            alternar_local_estoque(local_id); flash("Status do local atualizado.")
        except ValueError as erro:
            flash(str(erro))
        return redirect(url_for("locais_estoque_cadastro"))

    @app.route("/op/<int:op_id>/pallets/organizar", methods=["GET", "POST"])
    @perfil_permitido("pcp", "producao")
    def organizar_pallets_op(op_id):
        try:
            op = buscar_op_por_id(op_id)
            if not op:
                raise ValueError("OP nao encontrada.")
            if request.method == "POST":
                chave = request.form.get("idempotency_key") or ""
                esperada = session.get(f"op_{op_id}_palletizacao_chave")
                if not chave or chave != esperada:
                    raise ValueError("Solicitacao de organizacao expirada. Atualize a pagina.")
                pallet_id = request.form.get("pallet_id")
                if request.form.get("acao") == "criar":
                    pallet = criar_pallet(
                        usuario=session.get("nome") or "Usuario nao identificado",
                        idempotency_key=f"{chave}-CRIAR",
                        localizacao_atual_id=(int(request.form["localizacao_atual_id"])
                                              if request.form.get("localizacao_atual_id") else None),
                        posicao_atual=(request.form.get("posicao_atual") or "").strip() or None,
                        observacao=f"Criado durante organizacao da OP #{op_id}",
                    )
                    pallet_id = pallet["id"]
                    flash(f"Pallet {pallet['codigo']} criado. Selecione as posicoes para vincular.")
                ids = request.form.getlist("caixa_ids")
                if ids:
                    permitidas = {int(item["id"]) for item in resumo_organizacao_op(op_id)["sem_pallet"]}
                    selecionadas = [int(item) for item in ids]
                    if not selecionadas or any(item not in permitidas for item in selecionadas):
                        raise ValueError("A selecao contem caixa/posicao fora da OP ou ja movimentada.")
                    if not pallet_id:
                        raise ValueError("Selecione ou crie um pallet de destino.")
                    adicionar_caixas(
                        int(pallet_id), selecionadas,
                        usuario=session.get("nome") or "Usuario nao identificado",
                        idempotency_key=f"{chave}-VINCULAR",
                        dados={"op_id": op_id, "origem": "ENCERRAMENTO_OP"},
                    )
                    flash(f"{len(selecionadas)} caixa(s)/posicao(oes) organizadas com sucesso.")
                session.pop(f"op_{op_id}_palletizacao_chave", None)
                return redirect(url_for("organizar_pallets_op", op_id=op_id))
            chave = str(uuid.uuid4())
            session[f"op_{op_id}_palletizacao_chave"] = chave
            return render_template(
                "op_organizar_pallets.html", op=op,
                organizacao=resumo_organizacao_op(op_id),
                pallets=_pallets_ativos_organizacao(),
                locais=listar_locais_pallet(), chave=chave,
            )
        except (TypeError, ValueError) as erro:
            flash(str(erro))
            return redirect(url_for("embalagem_secundaria", op_id=op_id))

    @app.get("/expedicao/pallets")
    @perfil_permitido("pcp", "qualidade")
    def pallets_expedicao():
        filtros = {nome: request.args.get(nome, "") for nome in (
            "codigo", "status", "produto", "op", "localizacao", "posicao",
            "condicao", "disponibilidade", "restricao",
        )}
        filtros_sem_pallet = {nome: request.args.get(f"sem_{nome}", "") for nome in (
            "op", "produto", "condicao", "localizacao",
        )}
        visao = visao_estoque_por_pallet(filtros, filtros_sem_pallet)
        return render_template(
            "pallets.html", pallets=visao["pallets"], sem_pallet=visao["sem_pallet"],
            indicadores=visao["indicadores"], filtros=filtros,
            filtros_sem_pallet=filtros_sem_pallet, locais=listar_locais_pallet(),
            pode_criar=session.get("perfil") in {"admin", "pcp"},
            status_opcoes=("ABERTO", "EM_FORMACAO", "DISPONIVEL", "RESERVADO",
                            "PARCIALMENTE_CARREGADO", "CARREGADO", "ENCERRADO", "CANCELADO"),
        )

    @app.get("/expedicao/pallets/novo")
    @perfil_permitido("pcp")
    def novo_pallet_expedicao():
        chave = session.get("pallet_criacao_chave") or str(uuid.uuid4())
        session["pallet_criacao_chave"] = chave
        return render_template("pallet_novo.html", locais=listar_locais_pallet(), chave=chave)

    @app.post("/expedicao/pallets/novo")
    @perfil_permitido("pcp")
    def criar_pallet_expedicao():
        try:
            chave = request.form.get("idempotency_key")
            if not chave or chave != session.get("pallet_criacao_chave"):
                raise ValueError("Solicitacao de criacao invalida. Reabra o formulario.")
            localizacao = request.form.get("localizacao_atual_id") or None
            pallet = criar_pallet(
                usuario=session.get("nome") or "Usuario nao identificado",
                idempotency_key=chave,
                localizacao_atual_id=int(localizacao) if localizacao else None,
                posicao_atual=(request.form.get("posicao_atual") or "").strip() or None,
                observacao=(request.form.get("observacao") or "").strip() or None,
            )
            session.pop("pallet_criacao_chave", None)
            flash(f"Pallet {pallet['codigo']} criado com sucesso.")
            return redirect(url_for("detalhe_pallet_expedicao", pallet_id=pallet["id"]))
        except (TypeError, ValueError) as erro:
            flash(str(erro))
            return redirect(url_for("novo_pallet_expedicao"))

    @app.get("/expedicao/pallets/localizar")
    @perfil_permitido("pcp", "qualidade")
    def localizar_pallet_expedicao():
        codigo = request.args.get("codigo") or ""
        pallet = buscar_pallet_por_codigo(codigo)
        if not pallet:
            flash(f"Pallet {codigo.strip() or 'informado'} nao encontrado.")
            return redirect(url_for("pallets_expedicao", codigo=codigo.strip()))
        return redirect(url_for("detalhe_pallet_expedicao", pallet_id=pallet["id"]))

    @app.get("/expedicao/pallets/<int:pallet_id>")
    @perfil_permitido("pcp", "qualidade", "expedicao", "admin", "gerencia")
    def detalhe_pallet_expedicao(pallet_id):
        try:
            pallet = consultar_pallet(pallet_id)
        except ValueError as erro:
            flash(str(erro))
            return redirect(url_for("pallets_expedicao"))
        aba = request.args.get("aba", "visao-geral")
        if aba not in {"visao-geral", "caixas", "ops", "movimentacoes"}:
            aba = "visao-geral"
        chave_remocao = session.get(f"pallet_{pallet_id}_remocao_chave") or str(uuid.uuid4())
        session[f"pallet_{pallet_id}_remocao_chave"] = chave_remocao
        etiqueta = estado_etiqueta_pallet(pallet_id)
        return render_template(
            "pallet_detalhe.html", pallet=pallet, aba=aba,
            eventos=listar_eventos_pallet(pallet_id),
            chave_remocao=chave_remocao,
            locais=listar_locais_pallet(),
            chave_ciclo=session.setdefault(f"pallet_{pallet_id}_ciclo_chave", str(uuid.uuid4())),
            pode_operar=session.get("perfil") in {"admin", "pcp", "expedicao"},
            pode_risco=session.get("perfil") in {"admin", "gerencia"},
            outros_pallets=listar_pallets_destino(pallet_id),
            etiqueta=etiqueta,
        )

    @app.route("/expedicao/pallets/<int:pallet_id>/etiqueta", methods=["GET", "POST"])
    @perfil_permitido("expedicao", "pcp", "admin", "gerencia")
    def etiqueta_pallet_expedicao(pallet_id):
        try:
            pallet = consultar_pallet(pallet_id)
            estado = estado_etiqueta_pallet(pallet_id)
            chave_sessao = f"pallet_{pallet_id}_etiqueta_chave"
            if request.method == "POST":
                chave = request.form.get("idempotency_key") or ""
                if not chave or chave != session.get(chave_sessao):
                    raise ValueError("Solicitacao de impressao expirada. Reabra a etiqueta.")
                excecao = request.form.get("excecao_cancelado") == "1"
                if excecao and session.get("perfil") not in {"admin", "gerencia"}:
                    raise ValueError("Somente administracao pode autorizar etiqueta de pallet cancelado.")
                compacto = request.form.get("formato") == "pdf-100x50"
                impresso = registrar_impressao_etiqueta(
                    pallet_id,
                    usuario=session.get("nome") or "Usuario nao identificado",
                    idempotency_key=chave,
                    justificativa=(request.form.get("justificativa") or "").strip() or None,
                    permitir_cancelado=excecao,
                    renderizar=gerar_pdf_pallet if compacto else None,
                )
                session.pop(chave_sessao, None)
                if compacto:
                    dados, pdf = impresso
                    return resposta_etiqueta_pdf(pdf, f"etiqueta-{dados['codigo']}-v{dados['versao']}.pdf")
                return redirect(url_for(
                    "etiqueta_pallet_expedicao", pallet_id=pallet_id,
                    versao=impresso["versao"], imprimir=1,
                ))
            chave = session.get(chave_sessao) or str(uuid.uuid4())
            session[chave_sessao] = chave
            versao_solicitada = request.args.get("versao", type=int)
            versao = (
                versao_solicitada if versao_solicitada == estado["ultima_versao"]
                else estado["proxima_versao"]
            )
            detalhe_url = url_for(
                "detalhe_pallet_expedicao", pallet_id=pallet_id, _external=True,
            )
            etiqueta = montar_etiqueta(pallet, detalhe_url, versao)
            return render_template(
                "pallet_etiqueta.html", etiqueta=etiqueta, estado=estado,
                chave=chave, auto_imprimir=request.args.get("imprimir") == "1",
                pode_excecao=session.get("perfil") in {"admin", "gerencia"},
            )
        except (TypeError, ValueError) as erro:
            flash(str(erro))
            return redirect(url_for("detalhe_pallet_expedicao", pallet_id=pallet_id))

    @app.post("/expedicao/pallets/<int:pallet_id>/agrupar")
    @perfil_permitido("pcp", "admin")
    def agrupar_pallets_expedicao(pallet_id):
        try:
            chave = request.form.get("idempotency_key") or ""
            if chave != session.get(f"pallet_{pallet_id}_ciclo_chave"):
                raise ValueError("Solicitação expirada. Reabra o pallet.")
            resultado = agrupar_pallets(
                pallet_id, request.form.getlist("pallet_origem_ids"),
                usuario=session.get("nome") or "Usuario nao identificado",
                idempotency_key=chave,
                justificativa=(request.form.get("justificativa") or "").strip() or None,
            )
            flash(f"Pallets agrupados em {resultado['codigo']} com rastreabilidade preservada.")
        except (TypeError, ValueError) as erro:
            flash(str(erro))
        return redirect(url_for("detalhe_pallet_expedicao", pallet_id=pallet_id,
                                aba="movimentacoes"))

    @app.post("/expedicao/pallets/<int:pallet_id>/ciclo")
    @perfil_permitido("pcp", "expedicao", "admin", "gerencia")
    def operar_ciclo_pallet_expedicao(pallet_id):
        try:
            chave = request.form.get("idempotency_key") or ""
            if chave != session.get(f"pallet_{pallet_id}_ciclo_chave"):
                raise ValueError("Solicitação expirada. Reabra o pallet.")
            usuario = session.get("nome") or "Usuario nao identificado"
            perfil = session.get("perfil")
            acao = request.form.get("acao")
            justificativa = (request.form.get("justificativa") or "").strip() or None
            if acao in {"mover", "devolver"}:
                if perfil not in {"pcp", "expedicao", "admin"}:
                    raise ValueError("Perfil sem permissão para movimentar pallet.")
                mover_pallet(
                    pallet_id, int(request.form.get("local_destino_id") or 0),
                    posicao_destino=(request.form.get("posicao_destino") or "").strip() or None,
                    usuario=usuario, idempotency_key=chave, motivo=justificativa,
                    evento_tipo="PALLET_DEVOLVIDO_ESTOQUE" if acao == "devolver" else "PALLET_MOVIMENTADO",
                    evento_origem_id=int(request.form.get("evento_origem_id") or 0) or None,
                    versao_esperada=int(request.form.get("versao_esperada"))
                    if request.form.get("versao_esperada") not in (None, "") else None,
                )
            elif acao == "encerrar":
                if perfil not in {"pcp", "admin"}:
                    raise ValueError("Perfil sem permissão para encerrar pallet.")
                encerrar_pallet(pallet_id, usuario=usuario, idempotency_key=chave,
                                justificativa=justificativa)
            elif acao == "reabrir":
                if perfil not in {"admin", "gerencia"}:
                    raise ValueError("Perfil sem permissão para reabrir pallet.")
                reabrir_pallet(pallet_id, usuario=usuario, idempotency_key=chave,
                               justificativa=justificativa)
            elif acao == "cancelar":
                if perfil not in {"admin", "gerencia"}:
                    raise ValueError("Perfil sem permissão para cancelar pallet.")
                cancelar_pallet(pallet_id, usuario=usuario, idempotency_key=chave,
                                justificativa=justificativa)
            else:
                raise ValueError("Ação logística inválida.")
            session.pop(f"pallet_{pallet_id}_ciclo_chave", None)
            flash("Operação logística registrada com sucesso.")
        except (TypeError, ValueError) as erro:
            flash(str(erro))
        return redirect(url_for("detalhe_pallet_expedicao", pallet_id=pallet_id,
                                aba="movimentacoes"))

    @app.get("/expedicao/pallets/<int:pallet_id>/adicionar")
    @perfil_permitido("pcp")
    def adicionar_caixas_pallet_expedicao(pallet_id):
        try:
            pallet = consultar_pallet(pallet_id)
        except ValueError as erro:
            flash(str(erro))
            return redirect(url_for("pallets_expedicao"))
        filtros = {nome: request.args.get(nome, "") for nome in (
            "op", "produto", "codigo", "localizacao",
        )}
        chave = session.get(f"pallet_{pallet_id}_adicao_chave") or str(uuid.uuid4())
        session[f"pallet_{pallet_id}_adicao_chave"] = chave
        caixas = listar_caixas_disponiveis_palletizacao(filtros)
        pallet_ocupado = bool(pallet.get("caixas"))
        for caixa in caixas:
            divergente = (
                pallet_ocupado
                and caixa.get("local_estoque_id") != pallet.get("localizacao_atual_id")
            )
            caixa["localizacao_divergente"] = divergente
            if divergente:
                local_mercadoria = caixa.get("localizacao_nome") or "Sem localização definida"
                local_pallet = pallet.get("localizacao_nome") or "Sem localização definida"
                caixa["motivo_divergencia"] = (
                    f'Esta posição está em "{local_mercadoria}", mas o pallet está '
                    f'em "{local_pallet}". Mova a mercadoria ou utilize um pallet vazio '
                    f'localizado em {local_mercadoria}.'
                )
        return render_template(
            "pallet_adicionar_caixas.html", pallet=pallet, filtros=filtros,
            caixas=caixas,
            locais=listar_locais_pallet(), chave=chave,
        )

    @app.post("/expedicao/pallets/<int:pallet_id>/adicionar")
    @perfil_permitido("pcp")
    def confirmar_adicao_caixas_pallet_expedicao(pallet_id):
        try:
            chave = request.form.get("idempotency_key") or ""
            if chave != session.get(f"pallet_{pallet_id}_adicao_chave"):
                raise ValueError("Solicitacao de adicao invalida. Reabra a selecao.")
            ids = request.form.getlist("caixa_ids")
            usuario = session.get("nome") or "Usuario nao identificado"
            caixas = {str(item["id"]): item for item in listar_caixas_disponiveis_palletizacao({})
                      if str(item["id"]) in set(ids)}
            for caixa_id in ids:
                caixa = caixas.get(str(caixa_id))
                if not caixa:
                    raise ValueError("Caixa/posicao selecionada nao esta disponivel.")
                chave_item = f"{chave}:{caixa_id}"
                if str(caixa.get("unidade_estoque") or "").upper() == "PACOTE":
                    palletizar_quantidade_pacote(
                        pallet_id, int(caixa_id), request.form.get(f"quantidade_galinhas_{caixa_id}"),
                        usuario=usuario, idempotency_key=chave_item,
                    )
                else:
                    adicionar_caixas(pallet_id, [caixa_id], usuario=usuario,
                                     idempotency_key=chave_item)
            session.pop(f"pallet_{pallet_id}_adicao_chave", None)
            flash(f"{len(ids)} caixa(s)/posicao(oes) vinculada(s) ao pallet com saldo preservado.")
            return redirect(url_for("detalhe_pallet_expedicao", pallet_id=pallet_id, aba="caixas"))
        except (TypeError, ValueError) as erro:
            flash(str(erro))
            return redirect(url_for("adicionar_caixas_pallet_expedicao", pallet_id=pallet_id))

    @app.post("/expedicao/pallets/<int:pallet_id>/remover")
    @perfil_permitido("pcp")
    def remover_caixas_pallet_expedicao(pallet_id):
        try:
            chave = request.form.get("idempotency_key") or ""
            if chave != session.get(f"pallet_{pallet_id}_remocao_chave"):
                raise ValueError("Solicitacao de remocao invalida. Reabra o pallet.")
            ids = request.form.getlist("caixa_ids")
            remover_caixas(
                pallet_id, ids, usuario=session.get("nome") or "Usuario nao identificado",
                idempotency_key=chave,
                justificativa=(request.form.get("justificativa") or "").strip() or None,
            )
            session.pop(f"pallet_{pallet_id}_remocao_chave", None)
            flash(f"{len(ids)} caixa(s)/posicao(oes) removida(s) do pallet.")
            return redirect(url_for("detalhe_pallet_expedicao", pallet_id=pallet_id, aba="movimentacoes"))
        except (TypeError, ValueError) as erro:
            flash(str(erro))
            return redirect(url_for("detalhe_pallet_expedicao", pallet_id=pallet_id, aba="caixas"))

    @app.get("/expedicao/pallets/<int:pallet_id>/transferir")
    @perfil_permitido("pcp")
    def transferir_caixas_pallet_expedicao(pallet_id):
        try:
            pallet = consultar_pallet(pallet_id)
            ids = {int(item) for item in request.args.getlist("caixa_ids")}
            selecionadas = [item for item in pallet["caixas"] if int(item["caixa_id"]) in ids]
            if not selecionadas or len(selecionadas) != len(ids):
                raise ValueError("Selecione caixas/posicoes validas do pallet de origem.")
            chave = str(uuid.uuid4())
            session[f"pallet_{pallet_id}_transferencia_chave"] = chave
            session[f"pallet_{pallet_id}_transferencia_ids"] = sorted(ids)
            return render_template(
                "pallet_transferir_caixas.html", pallet=pallet, caixas=selecionadas,
                destinos=listar_pallets_destino(pallet_id), chave=chave,
            )
        except (TypeError, ValueError) as erro:
            flash(str(erro))
            return redirect(url_for("detalhe_pallet_expedicao", pallet_id=pallet_id, aba="caixas"))

    @app.post("/expedicao/pallets/<int:pallet_id>/transferir")
    @perfil_permitido("pcp")
    def confirmar_transferencia_caixas_pallet_expedicao(pallet_id):
        try:
            chave = request.form.get("idempotency_key") or ""
            ids = [int(item) for item in request.form.getlist("caixa_ids")]
            if (chave != session.get(f"pallet_{pallet_id}_transferencia_chave") or
                    sorted(ids) != session.get(f"pallet_{pallet_id}_transferencia_ids")):
                raise ValueError("Solicitacao de transferencia invalida. Reabra a selecao.")
            destino_id = int(request.form.get("pallet_destino_id") or 0)
            destino = desagrupar_pallet(
                pallet_id, destino_id, ids,
                usuario=session.get("nome") or "Usuario nao identificado",
                idempotency_key=chave,
                justificativa=(request.form.get("justificativa") or "").strip() or None,
            )
            session.pop(f"pallet_{pallet_id}_transferencia_chave", None)
            session.pop(f"pallet_{pallet_id}_transferencia_ids", None)
            flash(f"{len(ids)} caixa(s)/posicao(oes) transferida(s) para {destino['codigo']}.")
            return redirect(url_for("detalhe_pallet_expedicao", pallet_id=destino_id, aba="movimentacoes"))
        except (TypeError, ValueError) as erro:
            flash(str(erro))
            return redirect(url_for("detalhe_pallet_expedicao", pallet_id=pallet_id, aba="caixas"))

    @app.route("/embalagem-primaria", methods=["GET", "POST"])
    @perfil_permitido("pcp", "producao")
    def embalagem_primaria():
        if request.method == "POST":
            try:
                op_id = int(request.form.get("op_id") or 0)
                op = buscar_op_por_id(op_id)
                if (op and validar_sku_operacional(op["sku"]) == "Galinha Inteira"
                        and not request.form.get("pallet_destino_id")
                        and len((request.form.get("pallet_justificativa") or "").strip()) < 5):
                    raise ValueError(
                        "Selecione um pallet para as posicoes PACOTE ou informe justificativa explicita."
                    )
                resultado = registrar_apontamento_embalagem_primaria(
                    op=op,
                    quantidade_bandejas=request.form.get("quantidade_bandejas"),
                    observacoes=request.form.get("observacoes") or "",
                    kg_produzidos=request.form.get("kg_produzidos"),
                    pacotes_1_ave=request.form.get("pacotes_1_ave"),
                    pacotes_2_aves=request.form.get("pacotes_2_aves"),
                    organizacao_encerramento={
                        "pallet_id": request.form.get("pallet_destino_id"),
                        "justificativa": request.form.get("pallet_justificativa"),
                    },
                    nao_conformes=_itens_nc_galinha_inteira(request.form),
                    usuario=session.get("nome") or "Usuário",
                    perfil=session.get("perfil") or "",
                    idempotency_key=request.form.get("idempotency_key") or str(uuid.uuid4()),
                    versao_esperada=request.form.get("versao_operacional"),
                    ip_origem=request.access_route[0] if request.access_route else request.remote_addr,
                    request_id=request.headers.get("X-Request-ID"),
                )
                if resultado.get("tipo") == "encerramento_primaria":
                    pallet_id = request.form.get("pallet_destino_id")
                    if pallet_id:
                        adicionar_caixas(
                            int(pallet_id), resultado.get("posicao_ids") or [],
                            usuario=session.get("nome") or "Usuario",
                            idempotency_key=f"{request.form.get('idempotency_key')}-PALLET",
                            dados={"op_id": op_id, "origem": "ENCERRAMENTO_PRIMARIA"},
                        )
                    else:
                        _validar_organizacao_encerramento(
                            op_id, justificativa=request.form.get("pallet_justificativa"),
                            usuario=session.get("nome") or "Usuario",
                            idempotency_key=f"{request.form.get('idempotency_key')}-EXCECAO-PALLET",
                        )
                    flash(
                        "Galinha Inteira encerrada na Embalagem Primaria. "
                        f"Posicoes: {', '.join(resultado['codigos_lote'])} | "
                        f"Pacotes: {resultado['unidades_vendaveis']:.0f} | "
                        f"Galinhas: {resultado['aves_embaladas']:.0f}."
                    )
                else:
                    flash("Embalagem Primária apontada com sucesso. O Estoque PI foi atualizado e a OP permanece pendente para Embalagem Secundária.")
            except (ValueError, PermissionError, RuntimeError) as erro:
                flash(str(erro))

            if request.form.get("retorno_consulta") == "1":
                return redirect(url_for("consultar_op", op_id=request.form.get("op_id")))
            return redirect(url_for("embalagem_primaria", op_id=request.form.get("op_id") or ""))

        op_id_selecionada = request.args.get("op_id", "")
        modo_edicao = request.args.get("editar") == "1"
        apontamento_edicao = None

        if modo_edicao and op_id_selecionada:
            try:
                apontamento_edicao = buscar_apontamento_embalagem_primaria_por_op(int(op_id_selecionada))
            except (TypeError, ValueError):
                apontamento_edicao = None

        ops = buscar_ops_para_embalagem_primaria()
        apontamentos = buscar_apontamentos_embalagem_primaria()
        saldos_pi = buscar_saldos_estoque_pi()
        caixas_pa = buscar_caixas_pa()
        resumo = calcular_resumo_estoques_pi_pa(saldos_pi, caixas_pa)

        return render_template(
            "embalagem_primaria.html",
            ops=ops,
            apontamentos=apontamentos,
            saldos_pi=saldos_pi,
            resumo=resumo,
            op_id_selecionada=str(op_id_selecionada),
            apontamento_edicao=apontamento_edicao,
            modo_edicao=modo_edicao,
            locais_segregacao=listar_locais_segregacao(),
            motivos_nc=MOTIVOS,
            chave_reversao_primaria=str(uuid.uuid4()),
            pallets_organizacao=_pallets_ativos_organizacao(),
        )

    @app.route("/embalagem-primaria/<int:op_id>/reverter", methods=["POST"])
    @perfil_permitido("admin", "pcp", "gerencia")
    def reverter_apontamento_primaria_route(op_id):
        try:
            resultado = reverter_apontamento_embalagem_primaria(
                op_id, motivo=request.form.get("motivo"),
                usuario=session.get("nome") or session.get("usuario_nome") or "Usuário",
                perfil=session.get("perfil"),
                idempotency_key=request.form.get("idempotency_key"),
                versao_esperada=request.form.get("versao_operacional"),
                ip_origem=request.access_route[0] if request.access_route else request.remote_addr,
                confirmacao=request.form.get("confirmacao") == "REVERTER_PRIMARIA",
            )
            flash(
                "Apontamento da Embalagem Primária revertido sem exclusão. "
                f"Saldo PI atual: {resultado['efeitos']['saldo_pi_posterior']}."
            )
        except (ValueError, PermissionError, RuntimeError) as erro:
            flash(str(erro))
        return redirect(url_for("embalagem_primaria", op_id=op_id))


    @app.route("/estoque-produtos")
    @perfil_permitido("pcp", "qualidade")
    def estoque_produtos():
        contexto = montar_contexto_estoque_produtos()

        return render_template(
            "estoque_produtos.html",
            **contexto
        )


    @app.route("/embalagem-secundaria/<int:op_id>/finalizar", methods=["POST"])
    @perfil_permitido("pcp", "producao")
    def finalizar_embalagem_secundaria(op_id):
        try:
            _validar_organizacao_encerramento(
                op_id, justificativa=request.form.get("pallet_justificativa"),
                usuario=session.get("nome") or "Usuario",
                idempotency_key=f"{request.form.get('idempotency_key')}-EXCECAO-PALLET",
            )
            fechamento = finalizar_embalagem_secundaria_op(
                op_id, nao_conformes=_itens_nc_caixas(request.form),
                conferencia_hash=request.form.get("conferencia_hash"),
                exigir_conferencia=True,
                usuario=session.get("nome") or "Usuário",
                perfil=session.get("perfil") or "",
                idempotency_key=request.form.get("idempotency_key"),
                versao_esperada=request.form.get("versao_operacional"),
                ip_origem=request.access_route[0] if request.access_route else request.remote_addr,
                request_id=request.headers.get("X-Request-ID"),
            )
            flash(
                ("A OP já estava encerrada; nenhum movimento foi duplicado. "
                 if fechamento.get("ja_encerrada") else "OP encerrada com sucesso. ")
                + f"PA operacional liberado: {fechamento['caixas_liberadas']} caixa(s) | "
                f"Peso líquido: {fechamento['peso_liquido_total']:.3f} kg | "
                f"Bandejas: {fechamento['bandejas_consumidas']:.0f}."
            )
        except (ValueError, PermissionError) as erro:
            if request.form.get("retorno_consulta") == "1":
                flash(str(erro))
                return redirect(url_for("consultar_op", op_id=op_id))
            return render_template(
                "erro_operacional.html", titulo=f"OP #{op_id} não encerrada",
                mensagem=str(erro), retorno=url_for("embalagem_secundaria", op_id=op_id),
                detalhe_op=url_for("consultar_op", op_id=op_id),
            ), 409
        except Exception as erro:
            app.logger.exception("Falha transacional ao encerrar a OP #%s", op_id)
            mensagem_publica = str(erro) if "Identificador:" in str(erro) else (
                "O encerramento falhou e foi revertido integralmente. "
                "Nenhum PI ou PA foi duplicado. Consulte o suporte com o número da OP."
            )
            return render_template(
                "erro_operacional.html", titulo=f"OP #{op_id} não encerrada",
                mensagem=mensagem_publica,
                retorno=url_for("embalagem_secundaria", op_id=op_id),
            ), 500

        if request.form.get("retorno_consulta") == "1":
            return redirect(url_for("consultar_op", op_id=op_id))
        return redirect(url_for("embalagem_secundaria", op_id=op_id))


    @app.route("/embalagem-secundaria/<int:op_id>/estornar", methods=["POST"])
    @perfil_permitido("pcp", "gerencia")
    def estornar_embalagem_secundaria_op(op_id):
        try:
            if not _csrf_estorno_valido():
                raise PermissionError("Sessão de confirmação expirada. Atualize a página e tente novamente.")
            resultado = estornar_op_integral(
                op_id,
                usuario=session.get("nome") or "Usuário",
                perfil=session.get("perfil"),
                motivo=request.form.get("justificativa"),
                idempotency_key=request.form.get("idempotency_key"),
                ip_origem=request.access_route[0] if request.access_route else request.remote_addr,
                confirmacao=request.form.get("confirmacao") == "ESTORNAR_INTEGRAL",
            )
            flash(
                "OP estornada com sucesso, sem exclusão de histórico. "
                f"Caixas estornadas: {resultado['caixas_estornadas']}."
            )
        except (ValueError, PermissionError) as erro:
            status = 403 if isinstance(erro, PermissionError) else 409
            return render_template(
                "erro_operacional.html", titulo="Estorno integral não executado",
                mensagem=str(erro), retorno=url_for("embalagem_secundaria", op_id=op_id),
            ), status
        return redirect(url_for("embalagem_secundaria", op_id=op_id))


    @app.route("/embalagem-secundaria/<int:op_id>/estorno/preflight")
    @perfil_permitido("pcp", "gerencia")
    def preflight_estorno_embalagem_secundaria_op(op_id):
        try:
            return jsonify(preflight_operacao_op(op_id, "ESTORNO_INTEGRAL"))
        except ValueError as erro:
            return jsonify({"permitido": False, "erro": str(erro), "op_id": op_id}), 404


    @app.route("/embalagem-secundaria/<int:op_id>/retomar", methods=["POST"])
    @perfil_permitido("pcp", "gerencia")
    def retomar_embalagem_secundaria_op(op_id):
        try:
            if not _csrf_estorno_valido():
                raise PermissionError("Sessão de confirmação expirada. Atualize a página e tente novamente.")
            resultado = retomar_embalagem_secundaria(
                op_id, usuario=session.get("nome") or "Usuário",
                perfil=session.get("perfil"),
                idempotency_key=request.form.get("idempotency_key"),
                ip_origem=request.access_route[0] if request.access_route else request.remote_addr,
                confirmacao=request.form.get("confirmacao") == "RETOMAR",
            )
            flash(
                "Embalagem Secundária retomada. Caixas válidas, estornos, PI e PA foram preservados; "
                "uma nova conferência será exigida antes do encerramento."
            )
            return redirect(url_for("embalagem_secundaria", op_id=op_id, retomada="1"))
        except (ValueError, PermissionError) as erro:
            status = 403 if isinstance(erro, PermissionError) else 409
            return render_template(
                "erro_operacional.html", titulo="Retomada não executada",
                mensagem=str(erro), retorno=url_for("embalagem_secundaria", op_id=op_id),
            ), status


    @app.route("/embalagem-secundaria/<int:op_id>/conferencia/confirmar", methods=["POST"])
    @perfil_permitido("pcp", "producao", "gerencia")
    def confirmar_conferencia_embalagem_secundaria(op_id):
        painel = request.form.get("painel_encerramento") == "1"
        try:
            if not _csrf_estorno_valido():
                raise PermissionError("Sessão de confirmação expirada. Atualize a página e tente novamente.")
            if request.form.get("confirmacao") != "1":
                raise ValueError("Confirme que conferiu os lançamentos da Embalagem Secundária.")
            conferencia = confirmar_conferencia_op(
                op_id, usuario=session.get("nome") or "Usuário",
                perfil=session.get("perfil") or "", hash_informado=request.form.get("conferencia_hash"),
            )
            _validar_organizacao_encerramento(
                op_id, justificativa=request.form.get("pallet_justificativa"),
                usuario=session.get("nome") or "Usuario",
                idempotency_key=f"{request.form.get('idempotency_key')}-EXCECAO-PALLET",
            )
            nao_conformes = None
            if painel and session.get("perfil") in {"admin", "pcp", "producao"}:
                nao_conformes = _itens_nc_caixas(request.form)
            resultado = finalizar_embalagem_secundaria_op(
                op_id, conferencia_hash=conferencia["hash"], exigir_conferencia=True,
                nao_conformes=nao_conformes,
                usuario=session.get("nome") or "Usuário", perfil=session.get("perfil") or "",
                idempotency_key=request.form.get("idempotency_key"),
                versao_esperada=request.form.get("versao_operacional"),
                ip_origem=request.access_route[0] if request.access_route else request.remote_addr,
                request_id=request.headers.get("X-Request-ID"),
            )
            flash(
                f"Conferência concluída e OP encerrada. PA operacional liberado: "
                f"{resultado['caixas_liberadas']} caixa(s) | "
                f"Peso líquido: {resultado['peso_liquido_total']:.3f} kg."
            )
        except (ValueError, PermissionError) as erro:
            if painel:
                session["erro_encerramento_secundaria"] = [op_id, str(erro)]
                return redirect(url_for(
                    "embalagem_secundaria", op_id=op_id, _anchor="pendencias-encerramento",
                    retorno_consulta=request.form.get("retorno_consulta"),
                ))
            if request.form.get("retorno_consulta") == "1":
                flash(str(erro))
                return redirect(url_for("consultar_op", op_id=op_id))
            return render_template(
                "erro_operacional.html", titulo=f"OP #{op_id} não encerrada",
                mensagem=str(erro), retorno=url_for("embalagem_secundaria", op_id=op_id),
                detalhe_op=url_for("consultar_op", op_id=op_id),
            ), 409
        except Exception as erro:
            app.logger.exception("Falha após conferência da OP #%s", op_id)
            mensagem_publica = str(erro) if "Identificador:" in str(erro) else (
                "A conferência foi preservada, mas o encerramento falhou e "
                "a transação operacional foi revertida integralmente."
            )
            return render_template(
                "erro_operacional.html", titulo=f"OP #{op_id} não encerrada",
                mensagem=mensagem_publica,
                retorno=url_for("embalagem_secundaria", op_id=op_id),
            ), 500
        if request.form.get("retorno_consulta") == "1":
            return redirect(url_for("consultar_op", op_id=op_id))
        return redirect(url_for("embalagem_secundaria", op_id=op_id, conferencia="1"))


    @app.route("/embalagem-secundaria/<int:op_id>/conferencia/relatorio.pdf")
    @perfil_permitido("pcp", "producao", "gerencia")
    def pdf_conferencia_embalagem_secundaria(op_id):
        op = buscar_op_por_id(op_id)
        if not op:
            flash("OP não encontrada.")
            return redirect(url_for("embalagem_secundaria"))
        conferencia = obter_conferencia_op(op_id, {"situacao": "todas", "ordem": "asc"})
        conferencia_pdf = conferencia.get("snapshot_documental") or conferencia
        pdf = gerar_relatorio_conferencia_embalagem_pdf(
            dict(op), conferencia_pdf, session.get("nome") or "Usuário não identificado",
        )
        resposta = send_file(
            BytesIO(pdf), mimetype="application/pdf", as_attachment=False,
            download_name=f"conferencia-embalagem-secundaria-op-{op_id}.pdf",
        )
        resposta.headers["Cache-Control"] = "no-store, private"
        return resposta


    @app.route("/embalagem-secundaria/<int:op_id>/caixas/<int:caixa_id>/estornar", methods=["POST"])
    @perfil_permitido("pcp", "gerencia")
    def estornar_caixa_embalagem_secundaria_rota(op_id, caixa_id):
        try:
            if not _csrf_estorno_valido():
                raise PermissionError("Sessão de confirmação expirada. Atualize a página e tente novamente.")
            motivo = str(request.form.get("motivo") or "").strip()
            detalhes = str(request.form.get("detalhes") or "").strip()
            if not motivo:
                raise ValueError("Selecione o motivo do estorno.")
            if motivo == "Outro" and not detalhes:
                raise ValueError("Descreva o motivo quando selecionar Outro.")
            justificativa = motivo if not detalhes else f"{motivo}: {detalhes}"
            resultado = estornar_caixa_embalagem_secundaria(
                op_id, caixa_id,
                usuario=session.get("nome") or "Usuário",
                perfil=session.get("perfil"),
                justificativa=justificativa,
                idempotency_key=request.form.get("idempotency_key"),
                ip_origem=request.access_route[0] if request.access_route else request.remote_addr,
            )
            flash(
                f"Caixa {resultado['codigo_caixa']} estornada. "
                "As demais caixas foram preservadas e as bandejas retornaram ao saldo da OP."
            )
        except (ValueError, PermissionError) as erro:
            flash(str(erro))
        return redirect(url_for("embalagem_secundaria", op_id=op_id))


    @app.route("/embalagem-secundaria/<int:op_id>/caixas/estornar-lote", methods=["POST"])
    @perfil_permitido("pcp", "gerencia")
    def estornar_caixas_embalagem_secundaria_lote_rota(op_id):
        try:
            if not _csrf_estorno_valido():
                raise PermissionError("Sessão de confirmação expirada. Atualize a página e tente novamente.")
            motivo = str(request.form.get("motivo") or "").strip()
            detalhes = str(request.form.get("detalhes") or "").strip()
            if not motivo:
                raise ValueError("Selecione o motivo do estorno.")
            if motivo == "Outro" and not detalhes:
                raise ValueError("Descreva o motivo quando selecionar Outro.")
            justificativa = motivo if not detalhes else f"{motivo}: {detalhes}"
            resultado = estornar_caixas_embalagem_secundaria_em_lote(
                op_id, request.form.getlist("caixa_ids[]"),
                usuario=session.get("nome") or "Usuário", perfil=session.get("perfil"),
                justificativa=justificativa, idempotency_key=request.form.get("idempotency_key"),
                ip_origem=request.access_route[0] if request.access_route else request.remote_addr,
            )
            impacto = resultado["impacto"]
            flash(
                f"{resultado['caixas_estornadas']} caixas estornadas com sucesso. "
                f"{impacto['bandejas']} bandejas, {impacto['peso_bruto']} kg brutos e "
                f"{impacto['peso_liquido']} kg líquidos foram revertidos."
            )
        except (ValueError, PermissionError) as erro:
            flash(str(erro))
        return redirect(url_for("embalagem_secundaria", op_id=op_id, conferencia="1"))

    def resposta_etiqueta_pdf(pdf, nome):
        resposta = send_file(BytesIO(pdf), mimetype="application/pdf", download_name=nome)
        resposta.headers["Cache-Control"] = "private, no-store"
        return resposta

    perfis_etiqueta_pdf = ("pcp", "producao", "gerencia", "expedicao")

    @app.post("/embalagem-secundaria/caixas/<int:caixa_id>/etiqueta.pdf")
    @perfil_permitido(*perfis_etiqueta_pdf)
    def pdf_etiqueta_caixa(caixa_id):
        if not _csrf_estorno_valido():
            abort(403, "Sessão expirada. Atualize a Embalagem Secundária e tente novamente.")
        if not 0 < caixa_id <= 2147483647:
            abort(404)
        try:
            codigo, pdf = solicitar_pdf_caixa(
                caixa_id, usuario=session.get("nome"), perfil=session.get("perfil"),
            )
        except LookupError as erro:
            abort(404, str(erro))
        except ValueError as erro:
            abort(409, str(erro))
        return resposta_etiqueta_pdf(pdf, f"etiqueta-{codigo}.pdf")

    @app.get("/embalagem-secundaria/etiqueta-teste.pdf")
    @perfil_permitido("pcp", "producao", "gerencia", "expedicao")
    def pdf_etiqueta_teste():
        modelo = request.args.get("modelo")
        if modelo is not None:
            if modelo not in AMOSTRAS:
                abort(404)
            return resposta_etiqueta_pdf(gerar_amostra(modelo), f"etiqueta-teste-{modelo}.pdf")
        return resposta_etiqueta_pdf(gerar_etiqueta_teste(), "w2w-etiqueta-teste-100x50.pdf")

    @app.get("/expedicao/etiquetas-teste")
    @perfil_permitido("pcp", "producao", "gerencia", "expedicao")
    def amostras_etiquetas():
        return render_template("etiquetas_teste.html")

    @app.get("/embalagem-secundaria/caixas/codigo/<codigo>")
    @perfil_permitido("pcp", "producao", "gerencia")
    def consultar_caixa_por_codigo(codigo):
        try:
            resposta = jsonify(resolver_identidade(codigo))
        except LookupError as erro:
            abort(404, str(erro))
        resposta.headers["Cache-Control"] = "private, no-store"
        return resposta

    @app.post("/embalagem-secundaria/<int:op_id>/caixas/<int:caixa_id>/etiqueta/reimprimir")
    @perfil_permitido("pcp", "gerencia")
    def reimprimir_etiqueta_caixa(op_id, caixa_id):
        resposta_json = request.accept_mimetypes.best == "application/json"
        try:
            if not _csrf_estorno_valido():
                raise PermissionError("Sessão de confirmação expirada. Atualize a página e tente novamente.")
            job_uuid = solicitar_reimpressao(caixa_id, usuario=session.get("nome") or "Usuário",
                                              justificativa=request.form.get("justificativa"), op_id=op_id)
            mensagem = f"Reimpressão solicitada e registrada na fila ({job_uuid[:8]})."
        except (ValueError, PermissionError) as erro:
            if resposta_json:
                return jsonify(mensagem=str(erro)), 403 if isinstance(erro, PermissionError) else 409
            mensagem = str(erro)
        if resposta_json:
            return jsonify(mensagem=mensagem)
        flash(mensagem)
        return redirect(url_for("embalagem_secundaria", op_id=op_id, conferencia="1"))

    @app.get("/embalagem-secundaria/caixas/<int:caixa_id>/consulta")
    @perfil_permitido("pcp", "producao", "gerencia", "expedicao", "qualidade")
    def consultar_caixa_individual(caixa_id):
        if not 0 < caixa_id <= 2147483647:
            abort(404)
        try:
            with transaction() as conn:
                caixa, ops = buscar_caixa_etiqueta_cursor(conn.cursor(), caixa_id)
                inativa = caixa_etiqueta_inativa(caixa, ops)
                caixa = dict(caixa)
        except LookupError:
            abort(404)
        jobs = listar_jobs_caixas([caixa_id]).get(caixa_id, [])
        habilitada = bool(app.config.get("LABEL_PRINTING_ENABLED", False))
        csrf = session.get("estorno_embalagem_csrf")
        if not csrf:
            csrf = secrets.token_urlsafe(32)
            session["estorno_embalagem_csrf"] = csrf
        caixa_fisica = (caixa.get("unidade_estoque") or "CAIXA").upper() == "CAIXA"
        emitir = bool(not inativa and caixa_fisica and ops and all(op["status"] for op in ops))
        resposta = app.make_response(render_template(
            "embalagem_caixa_consulta.html", caixa=caixa, ops=ops, jobs=jobs,
            identificador=identificador_caixa(caixa_id), csrf_estorno=csrf,
            emitir=emitir, impressao_automatica=habilitada,
            pode_emitir=session.get("perfil") in (*perfis_etiqueta_pdf, "admin"),
            reimprimir=habilitada and jobs and emitir
            and session.get("perfil") in {"admin", "pcp", "gerencia"},
        ))
        resposta.headers["Cache-Control"] = "private, no-store"
        resposta.headers["X-Floating-Content"] = "1"
        return resposta


    @app.route("/embalagem-secundaria", methods=["GET", "POST"])

    @perfil_permitido("pcp", "producao", "gerencia")
    def embalagem_secundaria():
        if request.method == "POST":
            inclusao_erro = False
            try:
                if request.form.get("modo_lancamento") == "lote":
                    codigos = registrar_caixas_pa_lote(request.form, usuario=session.get("nome"))
                    flash(f"{len(codigos)} caixas registradas no Estoque PA com sucesso.")
                else:
                    codigo_caixa = registrar_caixa_pa_manual(request.form, usuario=session.get("nome"))
                    flash(f"Caixa {codigo_caixa} registrada no Estoque PA com sucesso.")
            except ValueError as erro:
                flash(str(erro))
                inclusao_erro = True

            return redirect(url_for(
                "embalagem_secundaria", op_id=request.form.get("op_principal") or "",
                inclusao_erro="1" if inclusao_erro else None,
                ver_caixas=None if inclusao_erro else "1",
            ))

        saldos_pi = buscar_ops_com_saldo_pi()
        ops_aguardando_encerramento = listar_ops_aguardando_encerramento()
        op_id_selecionada = request.args.get("op_id", "")
        op_selecionada = None
        caixas_op = []
        fechamento_op = None
        conferencia_op = None
        retomada_op = None
        organizacao_pallets = None

        if op_id_selecionada:
            try:
                op_id_int = int(op_id_selecionada)
            except Exception:
                op_id_int = None

            if op_id_int:
                # A OP deve abrir para lançamento contínuo sempre que houver PI disponível.
                # O painel de fechamento é complementar e não pode impedir a abertura da tela de caixas.
                op_selecionada = next((item for item in saldos_pi if int(item["op_id"]) == op_id_int), None)

                try:
                    fechamento_op = preflight_encerramento_op(op_id_int)
                except Exception as erro:
                    app.logger.exception("Falha ao validar encerramento da OP #%s", op_id_int)
                    op_base = buscar_op_por_id(op_id_int)
                    fechamento_op = ({
                        "op": op_base, "status": op_base["status"],
                        "versao_operacional": int(op_base["versao_operacional"] or 0),
                        "pronta_para_encerramento": False, "pode_encerrar": False,
                        "bloqueios": [f"Não foi possível validar o encerramento: {erro}"],
                        "pendencias": [f"Não foi possível validar o encerramento: {erro}"],
                        "pi": {"saldo": 0}, "saldo_pi": 0, "caixas": 0,
                        "aves_vivas": 0, "mortes_antes_pendura": 0,
                        "bandejas_primaria": 0, "bandejas_consumidas": 0,
                        "descartes": 0, "condenacoes": 0,
                        "peso_liquido_total": 0,
                    } if op_base else None)

                # Quando o saldo PI chega a zero, a OP deixa de aparecer em saldos_pi.
                # Ainda assim ela precisa permanecer carregada para conferência e encerramento.
                if (op_selecionada is None and fechamento_op
                        and str(fechamento_op["op"]["status"] or "").upper()
                        not in {"ESTORNADA", "ESTORNADO", "CANCELADA", "CANCELADO"}):
                    op_base = fechamento_op["op"]
                    op_selecionada = {
                        "op_id": op_id_int,
                        "data_op": op_base["data"],
                        "sku": validar_sku_operacional(op_base["sku"]),
                        "saldo_bandejas": fechamento_op["pi"]["saldo"],
                    }

                try:
                    conferencia_op = obter_conferencia_op(op_id_int, request.args)
                    caixas_op = conferencia_op["caixas_exibidas"]
                except Exception:
                    caixas_op = []

                try:
                    retomada_op = preflight_retomada_embalagem_secundaria(op_id_int)
                except ValueError as erro:
                    retomada_op = {"permitido": False, "bloqueios": [str(erro)]}
                try:
                    organizacao_pallets = resumo_organizacao_op(op_id_int)
                except Exception:
                    app.logger.info(
                        "Organizacao em pallets indisponivel para a OP #%s neste schema.",
                        op_id_int,
                    )
                    organizacao_pallets = None

        estorno_habilitado = funcionalidade_estorno_habilitada()
        csrf_estorno = session.get("estorno_embalagem_csrf") or secrets.token_urlsafe(32)
        session["estorno_embalagem_csrf"] = csrf_estorno
        chaves_estorno = {int(caixa["id"]): str(uuid.uuid4()) for caixa in caixas_op}
        jobs_etiqueta = listar_jobs_caixas([caixa["id"] for caixa in caixas_op])

        tentativa_divergente = csrf_aprovacao = None
        if op_selecionada and fechamento_op and fechamento_op["status"] == "Aberta":
            conn = conectar()
            try:
                tentativa_divergente, _ = contexto_aprovacao_encerramento(
                    conn.cursor(), op_selecionada["op_id"], aberta=True,
                )
            finally:
                conn.close()
            if tentativa_divergente and session.get("perfil") == "admin":
                csrf_aprovacao = session.setdefault("csrf_aprovacao_encerramento", secrets.token_urlsafe(32))

        erro_encerramento = session.get("erro_encerramento_secundaria")
        if erro_encerramento and op_selecionada and erro_encerramento[0] == op_selecionada["op_id"]:
            session.pop("erro_encerramento_secundaria")
            erro_encerramento = erro_encerramento[1]
        else:
            erro_encerramento = None

        return render_template(
            "embalagem_secundaria.html",
            tentativa_divergente=tentativa_divergente,
            csrf_aprovacao=csrf_aprovacao,
            erro_encerramento=erro_encerramento,
            sku_galinha_inteira=SKU_GALINHA_INTEIRA,
            saldos_pi=saldos_pi,
            ops_aguardando_encerramento=ops_aguardando_encerramento,
            hoje=datetime.now().strftime("%Y-%m-%d"),
            bandejas_por_caixa=BANDEJAS_POR_CAIXA,
            op_selecionada=op_selecionada,
            caixas_op=caixas_op,
            caixas_fechamento=conferencia_op["caixas"] if conferencia_op else [],
            fechamento_op=fechamento_op,
            locais_segregacao=listar_locais_segregacao(),
            motivos_nc=MOTIVOS,
            estorno_habilitado=estorno_habilitado,
            pode_estornar_caixa=session.get("perfil") in {"admin", "pcp", "gerencia"},
            csrf_estorno=csrf_estorno,
            chaves_estorno=chaves_estorno,
            chave_estorno_lote=str(uuid.uuid4()),
            chave_inclusao_individual=str(uuid.uuid4()),
            chave_inclusao_lote=str(uuid.uuid4()),
            chave_retomada=str(uuid.uuid4()),
            chave_encerramento=str(uuid.uuid4()),
            conferencia_op=conferencia_op,
            retomada_op=retomada_op,
            jobs_etiqueta=jobs_etiqueta,
            label_printing_enabled=bool(app.config.get("LABEL_PRINTING_ENABLED", False)),
            organizacao_pallets=organizacao_pallets,
            data_fabricacao_padrao=(op_selecionada["data_op"] if op_selecionada else datetime.now().strftime("%Y-%m-%d")),
        )

    @app.route("/expedicao")
    @perfil_permitido("pcp", "qualidade", "gerencia", "expedicao")
    def expedicao():
        hoje = datetime.now()
        primeiro_dia_mes = hoje.replace(day=1).strftime("%Y-%m-%d")
        data_inicio = request.args.get("data_inicio") or primeiro_dia_mes
        data_fim = request.args.get("data_fim") or hoje.strftime("%Y-%m-%d")
        status = request.args.get("status") or "Todos"
        tipo_movimentacao = request.args.get("tipo") or "Todos"
        cliente_id = request.args.get("cliente_id") or None
        numero = request.args.get("numero") or ""
        produto = request.args.get("produto") or ""
        destino = request.args.get("destino") or ""
        pedido_numero = request.args.get("pedido_numero") or ""
        agrupamento_relatorio = request.args.get("agrupamento") or "ROMANEIO"

        expedicoes = buscar_expedicoes(data_inicio, data_fim, status, tipo_movimentacao,
                                       numero, cliente_id, produto, destino, pedido_numero)
        resumo = calcular_resumo_expedicao(expedicoes)
        expedicoes, paginacao = paginar_expedicoes(
            expedicoes, request.args.get("pagina"), request.args.get("por_pagina")
        )
        args_paginacao = request.args.to_dict()
        args_paginacao["por_pagina"] = paginacao["por_pagina"]
        url_anterior = url_proxima = None
        if paginacao["tem_anterior"]:
            url_anterior = url_for("expedicao", **{
                **args_paginacao, "pagina": paginacao["pagina"] - 1,
            })
        if paginacao["tem_proxima"]:
            url_proxima = url_for("expedicao", **{
                **args_paginacao, "pagina": paginacao["pagina"] + 1,
            })

        return render_template(
            "expedicao.html",
            expedicoes=expedicoes,
            resumo=resumo,
            data_inicio=data_inicio,
            data_fim=data_fim,
            status=status,
            tipo_movimentacao=tipo_movimentacao,
            marco=obter_marco_zero(),
            tipos_romaneio=TIPOS_ROMANEIO,
            tipos_saida=TIPOS_SAIDA,
            clientes=listar_clientes(somente_ativos=True), cliente_id=cliente_id,
            numero=numero, produto=produto, destino=destino,
            pedido_numero=pedido_numero,
            agrupamento_relatorio=agrupamento_relatorio,
            paginacao=paginacao, url_anterior=url_anterior, url_proxima=url_proxima,
            status_opcoes=["Todos", "Aberto", "Concluído", "Cancelado", "Estornado"]
        )

    @app.get("/expedicao/consultar-caixas")
    @perfil_permitido("pcp", "qualidade", "gerencia", "expedicao", "producao")
    def consulta_caixas_expedicao():
        filtros = {campo: request.args.get(campo, "").strip() for campo in CAMPOS_CONSULTA_CAIXAS}
        resultado = erro = None
        if request.args.get("pesquisar") == "1" or any(filtros.values()):
            try:
                resultado = pesquisar_caixas(filtros, request.args.get("pagina", 1, type=int))
            except ValueError as exc:
                erro = str(exc)
        parcial = request.headers.get("X-Caixas-Resultados") == "1"
        resposta = app.make_response((
            render_template(
                "_consulta_caixas_resultados.html" if parcial else "consulta_caixas_expedicao.html",
                filtros_caixas=filtros, resultado_caixas=resultado, erro_caixas=erro,
            ), 400 if erro else 200,
        ))
        resposta.headers["Cache-Control"] = "private, no-store"
        resposta.vary.add("X-Caixas-Resultados")
        if parcial:
            resposta.headers["X-Caixas-Resultados"] = "1"
        return resposta

    @app.route("/expedicao/novo", methods=["GET", "POST"])
    @perfil_permitido("pcp", "qualidade", "gerencia", "expedicao")
    def novo_romaneio_expedicao():
        hoje = datetime.now().strftime("%Y-%m-%d")

        if request.method == "POST":
            try:
                numero_romaneio = salvar_romaneio_expedicao(request.form)
                flash(f"Romaneio {numero_romaneio} criado com sucesso.")
                return redirect(url_for("expedicao"))
            except Exception as erro:
                flash(f"Erro ao criar romaneio: {erro}")

        return render_template(
            "novo_romaneio.html",
            hoje=hoje,
            tipos_romaneio=TIPOS_ROMANEIO,
            tipos_saida=TIPOS_SAIDA,
            destinos_controlados=DESTINOS_CONTROLADOS,
            clientes=listar_clientes(somente_ativos=True),
        )

    @app.route("/expedicao/<int:expedicao_id>", methods=["GET", "POST"])
    @perfil_permitido("pcp", "qualidade", "gerencia", "expedicao")
    def detalhe_romaneio_expedicao(expedicao_id):
        expedicao = buscar_expedicao_por_id(expedicao_id)

        if not expedicao:
            flash("Romaneio não encontrado.")
            return redirect(url_for("expedicao"))

        if request.method == "POST":
            try:
                acao = request.form.get("acao") or "reservar"
                if acao == "reservar":
                    if request.form.get("pa_nao_conforme_id"):
                        reservar_operacional(
                            expedicao_id, int(request.form.get("pa_nao_conforme_id")),
                            request.form.get("peso_kg"), request.form.get("quantidade_caixas"),
                            request.form.get("quantidade_bandejas"),
                        )
                    else:
                        caixa_ids = request.form.getlist("caixa_ids")
                        reservar_itens(
                            expedicao_id,
                            caixa_ids,
                            {
                                caixa_id: request.form.get(f"quantidade_pacotes_{caixa_id}")
                                for caixa_id in caixa_ids
                            },
                        )
                    flash("Itens reservados com sucesso.")
                elif acao == "remover":
                    if request.form.get("item_id"):
                        remover_reserva_operacional(expedicao_id, int(request.form.get("item_id")))
                    else:
                        remover_item_reservado(expedicao_id, int(request.form.get("caixa_id") or 0))
                    flash("Item removido e situação anterior restaurada.")
                elif acao == "concluir":
                    if request.form.get("confirmacao_conclusao") != "confirmado":
                        raise ValueError("Confirme conscientemente a conferência antes de concluir.")
                    concluir_romaneio(expedicao_id)
                    if expedicao["tipo_movimentacao"] == "HISTORICO_MARCO_ZERO":
                        flash("Romaneio histórico concluído. O estoque operacional não foi movimentado.")
                    else:
                        flash("Romaneio concluído e estoque baixado com sucesso.")
                elif acao == "cancelar":
                    if request.form.get("confirmacao_cancelamento") != "confirmado":
                        raise ValueError("Confirme o cancelamento antes de continuar.")
                    cancelar_romaneio(expedicao_id, request.form.get("justificativa"))
                    flash("Romaneio cancelado; reservas restauradas.")
                elif acao == "estornar":
                    estornar_romaneio(expedicao_id, request.form.get("justificativa"))
                    flash("Romaneio estornado; situações anteriores restauradas.")
                elif acao == "editar_cabecalho":
                    editar_romaneio_aberto(expedicao_id, request.form)
                    flash("Cabeçalho do romaneio atualizado.")
                elif acao == "salvar_historico":
                    registrar_itens_historicos(expedicao_id, [
                        {
                            "sku": "Galinha Inteira",
                            "quantidade_pacotes": request.form.get("inteira_pacotes_v1"),
                            "galinhas_por_pacote": 1,
                        },
                        {
                            "sku": "Galinha Inteira",
                            "quantidade_pacotes": request.form.get("inteira_pacotes_v2"),
                            "galinhas_por_pacote": 2,
                        },
                        {
                            "sku": "Galinha Cortada",
                            "quantidade": request.form.get("cortada_quantidade"),
                            "peso": request.form.get("cortada_peso"),
                        },
                    ])
                    flash("Totais históricos registrados.")
                else:
                    raise ValueError("Ação inválida.")
                return redirect(url_for("detalhe_romaneio_expedicao", expedicao_id=expedicao_id))
            except Exception as erro:
                flash(str(erro))

        expedicao = buscar_expedicao_por_id(expedicao_id)
        itens = buscar_itens_expedicao(expedicao_id)
        ops_selecionadas = {}
        caixas_selecionadas_ids = []
        for item in itens:
            if item["caixa_id"]:
                caixas_selecionadas_ids.append(int(item["caixa_id"]))
                if item["op_id"]:
                    chave_op = int(item["op_id"])
                    ops_selecionadas[chave_op] = ops_selecionadas.get(chave_op, 0) + 1
        resumo_itens = calcular_resumo_itens_expedicao(itens)
        resumo_mz = calcular_resumo_mz(itens)
        caixas_disponiveis = []
        estoque_sem_op = []
        if expedicao["status"] == "Aberto":
            if expedicao["tipo_movimentacao"] in {
                    "DESCARTE", "DEVOLUCAO", "TRANSFERENCIA_AUTORIZADA"
                }:
                estoque, _ = buscar_estoque_operacional()
                caixas_disponiveis = [
                    item for item in estoque
                    if avaliar_elegibilidade_expedicao(
                        item, tipo_movimentacao=expedicao["tipo_movimentacao"],
                        expedicao_id=expedicao_id,
                    )["elegivel"]
                ]
            elif expedicao["tipo_movimentacao"] in {"TRANSFERENCIA", "VENDA_DIRETA"}:
                estoque, _ = buscar_estoque_operacional()
                estoque_sem_op = [
                    item for item in estoque
                    if item["op_id"] is None
                    and int(item["id"]) not in caixas_selecionadas_ids
                    and avaliar_elegibilidade_expedicao(
                        item, tipo_movimentacao=expedicao["tipo_movimentacao"],
                        expedicao_id=expedicao_id,
                    )["elegivel"]
                ]

        return render_template(
            "romaneio_detalhe.html",
            expedicao=expedicao,
            itens=itens,
            resumo_itens=resumo_itens,
            resumo_mz=resumo_mz,
            caixas_disponiveis=caixas_disponiveis,
            estoque_sem_op=estoque_sem_op,
            ops_selecionadas=ops_selecionadas,
            caixas_selecionadas_ids=caixas_selecionadas_ids,
            plano_pedido=plano_romaneio(expedicao_id),
            saldos_legados=saldos_legados_operacionais() if expedicao["tipo_movimentacao"] in {"TRANSFERENCIA", "VENDA_DIRETA"} else [],
            tipo_descricao=TIPOS_SAIDA.get(expedicao["tipo_saida"], TIPOS_ROMANEIO.get(
                expedicao["tipo_movimentacao"], expedicao["tipo_movimentacao"])),
            skus=["Galinha Cortada", "Galinha Inteira"]
        )

    @app.get("/expedicao/<int:expedicao_id>/selecao-ops/<int:op_id>")
    @perfil_permitido("pcp", "qualidade", "gerencia", "expedicao")
    def carregar_op_romaneio(expedicao_id, op_id):
        try:
            op = buscar_op_para_romaneio(expedicao_id, op_id)
            caixas = buscar_caixas_elegiveis_op(
                expedicao_id, op_id, op_validada=op
            )
            for caixa in caixas:
                if (caixa.get("unidade_estoque") or "CAIXA").upper() == "CAIXA":
                    caixa["consulta_url"] = url_for("consultar_caixa_individual", caixa_id=caixa["id"])
            saldos = buscar_saldos_quantitativos_op(
                expedicao_id, op_id, op_validada=op
            )
            modalidades = buscar_modalidades_controle_op(
                expedicao_id, op_id, op_validada=op
            )
            mensagem = None
            if not caixas and not saldos:
                mensagem = (
                    "Esta OP não possui caixas disponíveis para inclusão no romaneio."
                    if modalidades["controle_caixas"]
                    else "Esta OP não possui saldo disponível para inclusão no romaneio."
                )
            return jsonify({
                "ok": True, "op": op, "caixas": caixas,
                "saldos_quantitativos": saldos,
                "modalidades": modalidades, "mensagem": mensagem,
            })
        except ValueError as erro:
            return jsonify({"ok": False, "mensagem": str(erro)}), 400

    @app.route("/expedicao/<int:expedicao_id>/adicionar-pallet", methods=["GET", "POST"])
    @perfil_permitido("pcp", "qualidade", "gerencia", "expedicao")
    def adicionar_pallet_romaneio(expedicao_id):
        expedicao = buscar_expedicao_por_id(expedicao_id)
        if not expedicao:
            flash("Romaneio não encontrado.")
            return redirect(url_for("expedicao"))
        resumo = None
        codigo = request.values.get("codigo") or ""
        try:
            if request.method == "POST":
                chave = request.form.get("idempotency_key")
                if chave != session.get(f"romaneio_{expedicao_id}_pallet_chave"):
                    raise ValueError("A seleção expirou. Pesquise o pallet novamente.")
                pallet_id = int(request.form.get("pallet_id") or 0)
                caixa_ids = request.form.getlist("caixa_ids")
                quantidades = {
                    caixa_id: request.form.get(f"quantidade_pacotes_{caixa_id}")
                    for caixa_id in caixa_ids
                }
                reservar_pallet_no_romaneio(
                    expedicao_id, pallet_id, caixa_ids, quantidades,
                    usuario=session.get("nome") or "Usuario nao identificado",
                    idempotency_key=chave,
                )
                session.pop(f"romaneio_{expedicao_id}_pallet_chave", None)
                flash(f"{len(caixa_ids)} item(ns) do pallet reservados com sucesso.")
                return redirect(url_for("detalhe_romaneio_expedicao", expedicao_id=expedicao_id))
            if codigo.strip():
                resumo = resumo_pallet_para_romaneio(expedicao_id, codigo)
                chave = str(uuid.uuid4())
                session[f"romaneio_{expedicao_id}_pallet_chave"] = chave
            else:
                chave = None
        except (TypeError, ValueError) as erro:
            flash(str(erro))
            chave = None
        return render_template(
            "romaneio_adicionar_pallet.html", expedicao=expedicao,
            resumo=resumo, codigo=codigo, idempotency_key=chave,
        )

    @app.get("/expedicao/<int:expedicao_id>/selecao-ops/<int:op_id>/caixas")
    @perfil_permitido("pcp", "qualidade", "gerencia", "expedicao")
    def pesquisar_caixas_op_romaneio(expedicao_id, op_id):
        try:
            caixas = buscar_caixas_por_op_e_peso(expedicao_id, op_id, request.args.get("peso"))
            peso_informado = bool(str(request.args.get("peso") or "").strip())
            mensagem = (
                "Nenhuma caixa desta OP corresponde ao peso informado."
                if peso_informado and not caixas else None
            )
            return jsonify({"ok": True, "caixas": caixas, "mensagem": mensagem})
        except ValueError as erro:
            return jsonify({"ok": False, "mensagem": str(erro)}), 400

    @app.post("/expedicao/<int:expedicao_id>/selecao-ops/<int:op_id>/reservar")
    @perfil_permitido("pcp", "qualidade", "gerencia", "expedicao")
    def reservar_caixas_op_romaneio(expedicao_id, op_id):
        dados = request.get_json(silent=True) or {}
        caixa_ids = dados.get("caixa_ids") or []
        try:
            reservar_itens(expedicao_id, caixa_ids, op_id_esperada=op_id)
            return jsonify({
                "ok": True,
                "mensagem": "Caixas selecionadas e acumuladas no romaneio.",
                "op": buscar_op_para_romaneio(expedicao_id, op_id),
            })
        except (TypeError, ValueError) as erro:
            return jsonify({"ok": False, "mensagem": str(erro)}), 400

    @app.put("/expedicao/<int:expedicao_id>/selecao-ops/<int:op_id>/saldos/<int:caixa_id>")
    @perfil_permitido("pcp", "qualidade", "gerencia", "expedicao")
    def atualizar_saldo_op_romaneio(expedicao_id, op_id, caixa_id):
        dados = request.get_json(silent=True) or {}
        try:
            if "quantidade_anterior_aves" not in dados:
                raise ValueError(
                    "A reserva foi alterada ou removida por outro usuário. Recarregue a OP."
                )
            saldo = atualizar_reserva_quantitativa(
                expedicao_id, op_id, caixa_id, dados.get("quantidade_aves"),
                dados.get("quantidade_anterior_aves"),
            )
            return jsonify({
                "ok": True,
                "mensagem": "Quantidade de aves atualizada no romaneio.",
                "saldo": saldo,
                "op": buscar_op_para_romaneio(expedicao_id, op_id),
            })
        except (TypeError, ValueError) as erro:
            conflito = "alterada ou removida por outro usuário" in str(erro)
            return jsonify({"ok": False, "mensagem": str(erro)}), 409 if conflito else 400

    @app.delete("/expedicao/<int:expedicao_id>/selecao-ops/<int:op_id>/saldos/<int:caixa_id>")
    @perfil_permitido("pcp", "qualidade", "gerencia", "expedicao")
    def remover_saldo_op_romaneio(expedicao_id, op_id, caixa_id):
        try:
            buscar_op_para_romaneio(expedicao_id, op_id)
            remover_item_reservado(expedicao_id, caixa_id, op_id_esperada=op_id)
            return jsonify({
                "ok": True,
                "mensagem": "Quantidade de aves removida do romaneio.",
                "op": buscar_op_para_romaneio(expedicao_id, op_id),
            })
        except (TypeError, ValueError) as erro:
            return jsonify({"ok": False, "mensagem": str(erro)}), 400

    @app.delete("/expedicao/<int:expedicao_id>/selecao-ops/<int:op_id>")
    @perfil_permitido("pcp", "qualidade", "gerencia", "expedicao")
    def remover_op_romaneio(expedicao_id, op_id):
        try:
            op = buscar_op_para_romaneio(expedicao_id, op_id)
            dados = request.get_json(silent=True) or {}
            confirmou = (
                dados.get("confirmar_remocao_itens") is True
                or dados.get("confirmar_remocao_caixas") is True
            )
            if op["selecionadas"] and not confirmou:
                raise ValueError("Confirme a remoção dos itens selecionados desta OP.")
            removidas = remover_itens_reservados_op(expedicao_id, op_id)
            return jsonify({
                "ok": True,
                "caixas_removidas": len(removidas),
                "caixa_ids": removidas,
            })
        except ValueError as erro:
            return jsonify({"ok": False, "mensagem": str(erro)}), 400

    @app.route("/expedicao/estoque")
    @perfil_permitido("pcp", "qualidade")
    def estoque_camara_expedicao():
        itens, resumo = buscar_estoque_operacional()
        saldos_legados = saldos_legados_operacionais()
        inventario_fisico = inventario_legado_fisico()
        consolidado = consolidar_estoque_camara(incluir_nao_conforme=True)
        resumo = alinhar_resumo_ao_consolidado(resumo, consolidado, saldos_legados)
        return render_template(
            "expedicao_estoque.html",
            itens=itens,
            resumo=resumo,
            consolidado=consolidado,
            saldos_legados=saldos_legados,
            inventario_fisico=inventario_fisico,
            marco=obter_marco_zero(),
        )

    @app.route("/expedicao/estoque/relatorio-consolidado.pdf")
    @perfil_permitido("pcp", "qualidade")
    def imprimir_consolidado_estoque_expedicao():
        incluir_parametro = request.args.get("incluir_nao_conforme", "0")
        if incluir_parametro not in {"0", "1"}:
            flash("A opção de estoque não conforme é inválida.")
            return redirect(url_for("estoque_camara_expedicao"))
        consolidado = consolidar_estoque_camara(
            incluir_nao_conforme=incluir_parametro == "1")
        pdf = gerar_relatorio_estoque_pdf(
            consolidado,
            usuario=session.get("nome") or "Usuário não identificado",
        )
        resposta = send_file(
            BytesIO(pdf), mimetype="application/pdf", as_attachment=False,
            download_name="posicao-consolidada-estoque-camara.pdf",
        )
        resposta.headers["Cache-Control"] = "no-store, private"
        return resposta

    @app.route("/expedicao/nao-conformes")
    @perfil_permitido("pcp", "qualidade", "gerencia")
    def nao_conformes_expedicao():
        filtros = {nome: request.args.get(nome, "") for nome in (
            "produto", "apresentacao", "caracteristica", "situacao", "busca",
        )}
        saldos, opcoes, filtros = listar_saldos_nc(filtros)
        itens, _ = buscar_estoque_operacional()
        return render_template(
            "expedicao_nao_conformes.html",
            saldos=saldos, opcoes=opcoes, filtros=filtros,
            rotulos_situacoes=ROTULOS_SITUACOES,
            relatorios=listar_relatorios_nc(),
            itens=[item for item in itens if item["condicao"] == "NAO_CONFORME"],
        )

    @app.post("/expedicao/nao-conformes/relatorio/previa")
    @perfil_permitido("pcp", "qualidade", "gerencia")
    def previa_verificacao_nc_expedicao():
        try:
            previa = consolidar_selecao(request.form.getlist("saldo_id"))
            return jsonify({
                "token": previa["token"],
                "quantidade_registros": previa["quantidade_registros"],
                "secoes": [{
                    "produto": secao["produto"], "apresentacao": secao["apresentacao"],
                    "unidades": secao["unidades"],
                    "totais": {k: str(v) for k, v in secao["totais"].items()},
                } for secao in previa["secoes"]],
            })
        except ValueError as erro:
            return jsonify({"erro": str(erro)}), 409

    @app.post("/expedicao/nao-conformes/relatorio/gerar")
    @perfil_permitido("pcp", "qualidade", "gerencia")
    def gerar_verificacao_nc_expedicao():
        filtros = {nome: request.form.get(nome, "") for nome in (
            "produto", "apresentacao", "caracteristica", "situacao", "busca",
        )}
        try:
            relatorio = emitir_relatorio_nc(
                request.form.getlist("saldo_id"), request.form.get("snapshot_token"), filtros,
                usuario=session.get("nome") or "Usuário não identificado",
                perfil=session.get("perfil") or "não identificado",
            )
        except ValueError as erro:
            flash(str(erro))
            return redirect(url_for("nao_conformes_expedicao", **filtros))
        resposta = send_file(
            BytesIO(gerar_relatorio_nc_pdf(relatorio)), mimetype="application/pdf",
            as_attachment=False, download_name=f"{relatorio['numero']}.pdf",
        )
        resposta.headers["Cache-Control"] = "no-store, private"
        return resposta

    @app.get("/expedicao/nao-conformes/relatorio/<int:relatorio_id>.pdf")
    @perfil_permitido("pcp", "qualidade", "gerencia")
    def reimprimir_verificacao_nc_expedicao(relatorio_id):
        try:
            relatorio = obter_relatorio_nc(relatorio_id)
        except ValueError as erro:
            flash(str(erro))
            return redirect(url_for("nao_conformes_expedicao"))
        if not relatorio:
            flash("Relatório de verificação não encontrado.")
            return redirect(url_for("nao_conformes_expedicao"))
        resposta = send_file(
            BytesIO(gerar_relatorio_nc_pdf(relatorio)), mimetype="application/pdf",
            as_attachment=False, download_name=f"{relatorio['numero']}.pdf",
        )
        resposta.headers["Cache-Control"] = "no-store, private"
        return resposta

    @app.route("/expedicao/estoque/<int:caixa_id>/bloquear", methods=["POST"])
    @perfil_permitido("pcp", "qualidade")
    def bloquear_estoque_expedicao(caixa_id):
        try:
            bloquear_produto(
                caixa_id,
                request.form.get("motivo"),
                request.form.get("observacao"),
            )
            flash("Produto bloqueado e segregado como não conforme.")
        except ValueError as erro:
            flash(str(erro))
        return redirect(request.referrer or url_for("estoque_camara_expedicao"))

    @app.route("/expedicao/estoque/<int:caixa_id>/destinar", methods=["POST"])
    @perfil_permitido("pcp", "qualidade")
    def destinar_estoque_expedicao(caixa_id):
        try:
            destinar_produto(
                caixa_id,
                request.form.get("destino"),
                request.form.get("justificativa"),
            )
            flash("Destinação registrada com histórico preservado.")
        except ValueError as erro:
            flash(str(erro))
        return redirect(url_for("nao_conformes_expedicao"))

    @app.route("/expedicao/historico")
    @perfil_permitido("pcp", "qualidade", "gerencia", "expedicao")
    def historico_estoque_expedicao():
        filtros = {nome: request.args.get(nome, "") for nome in (
            "pallet", "romaneio", "op", "tipo_evento", "usuario",
            "data_inicio", "data_fim",
        )}
        return render_template(
            "expedicao_historico.html",
            eventos=listar_historico_logistico(
                filtros, eventos_estoque=buscar_historico_estoque(),
            ), filtros=filtros,
        )

    @app.route("/expedicao/<int:expedicao_id>/imprimir")
    @perfil_permitido("pcp", "qualidade", "gerencia", "expedicao")
    def imprimir_romaneio_expedicao(expedicao_id):
        expedicao = buscar_expedicao_por_id(expedicao_id)
        if not expedicao:
            flash("Romaneio não encontrado.")
            return redirect(url_for("expedicao"))
        registrar_emissao_romaneio(expedicao_id)
        expedicao = buscar_expedicao_por_id(expedicao_id)
        itens = buscar_itens_expedicao(expedicao_id)
        return render_template(
            "romaneio_impressao.html",
            expedicao=expedicao,
            itens=itens,
            empresa_emitente=EMPRESA_EMITENTE,
            estabelecimento_documento=ESTABELECIMENTO_DOCUMENTO,
            identificacao_tecnologia=IDENTIFICACAO_TECNOLOGIA,
            resumo=calcular_resumo_itens_expedicao(itens),
            tipo_descricao=TIPOS_SAIDA.get(expedicao["tipo_saida"], TIPOS_ROMANEIO.get(
                expedicao["tipo_movimentacao"], expedicao["tipo_movimentacao"])),
            emissao_formatada=formatar_data_hora_emissao_manaus(
                expedicao["emitido_em"]
            ),
            conclusao_formatada=formatar_data_hora_emissao_manaus(
                expedicao["concluido_em"]
            ),
            data_romaneio_formatada=formatar_data_brasileira(expedicao["data"]),
            documento_cliente_formatado=formatar_documento_brasileiro(
                expedicao["cliente_documento"]
            ),
        )

    @app.route("/expedicao/relatorio-entregas.pdf")
    @perfil_permitido("pcp", "qualidade", "gerencia")
    def relatorio_entregas_expedicao():
        filtros = {
            "numero": request.args.get("numero") or "",
            "data_inicio": request.args.get("data_inicio") or "",
            "data_fim": request.args.get("data_fim") or "",
            "status": request.args.get("status") or "Todos",
            "tipo": request.args.get("tipo") or "Todos",
            "cliente_id": request.args.get("cliente_id") or None,
            "produto": request.args.get("produto") or "",
            "destino": request.args.get("destino") or "",
            "agrupamento": request.args.get("agrupamento") or "ROMANEIO",
            "pedido_numero": request.args.get("pedido_numero") or "",
        }
        argumentos = [
            filtros["data_inicio"], filtros["data_fim"], filtros["status"], filtros["tipo"],
            filtros["numero"], filtros["cliente_id"], filtros["produto"], filtros["destino"],
        ]
        if filtros["pedido_numero"]:
            argumentos.append(filtros["pedido_numero"])
        expedicoes = buscar_expedicoes(*argumentos)
        cliente_selecionado = None
        if filtros["cliente_id"]:
            cliente_selecionado = next(
                (item["razao_social"] for item in listar_clientes(somente_ativos=False)
                 if str(item["id"]) == str(filtros["cliente_id"])),
                None,
            )
        pdf = gerar_relatorio_entregas_pdf(
            expedicoes, filtros, cliente_selecionado=cliente_selecionado,
            usuario=session.get("nome") or "Usuário não identificado",
            agrupamento=filtros["agrupamento"],
        )
        nome_arquivo = "relatorio-entregas-por-op.pdf" if filtros["agrupamento"].upper() == "OP" else "relatorio-entregas-por-romaneio.pdf"
        return send_file(
            BytesIO(pdf), mimetype="application/pdf", as_attachment=False,
            download_name=nome_arquivo,
        )
