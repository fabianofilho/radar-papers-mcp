"""Mensagem clara quando o LLM local está fora do ar, com ou sem job na fila de GPU."""

from __future__ import annotations

import os
from datetime import date, datetime
from pathlib import Path

import httpx
import pytest
import respx

from radar_papers_mcp.llm.fila_gpu import GENERICA, mensagem_llm_indisponivel
from radar_papers_mcp.llm.qwen_client import QwenClient, QwenIndisponivel
from radar_papers_mcp.mcp_server.tools.papers import resumir_paper
from radar_papers_mcp.store.db import conectar
from radar_papers_mcp.store.queries import gravar
from tests.test_papers import ENDPOINT, MODELO, _paper


def _job(rodando: Path, arquivo: str, quando: datetime, conteudo: str | None = None) -> Path:
    """Cria o .job com o mtime fixado em `quando` (hora local)."""
    caminho = rodando / arquivo
    caminho.write_text(conteudo if conteudo is not None else "gpu=1\n")
    instante = quando.timestamp()
    os.utime(caminho, (instante, instante))
    return caminho


def _hoje_as(hora: int, minuto: int) -> datetime:
    return datetime.combine(date.today(), datetime.min.time()).replace(hour=hora, minute=minuto)


def test_formato_antigo_usa_nome_do_conteudo_e_mtime(fila_rodando: Path) -> None:
    _job(
        fila_rodando,
        "20200102-055046-llm-qwen35b-principal.job",
        _hoje_as(5, 50),
        "nome=llm-qwen35b-principal\ndir=/x\ngpu=1\nlimite_h=2\n",
    )
    assert mensagem_llm_indisponivel() == (
        "O modelo local está ocupado pela fila de jobs de GPU da dbf "
        "(job em execução: llm-qwen35b-principal, desde 05:50). Tente de novo mais tarde."
    )


def test_nome_manual_do_arquivo_usa_nome_do_conteudo(fila_rodando: Path) -> None:
    _job(
        fila_rodando,
        "0c3-11-c3-llm-qwen35b-principal.job",
        _hoje_as(10, 15),
        "nome=c3-llm-qwen35b-principal\ngpu=1\n",
    )
    assert "(job em execução: c3-llm-qwen35b-principal, desde 10:15)" in (
        mensagem_llm_indisponivel()
    )


def test_sem_nome_no_conteudo_usa_nome_do_arquivo(fila_rodando: Path) -> None:
    _job(fila_rodando, "0c3-11-treino.job", _hoje_as(7, 5), "gpu=1\nlimite_h=3\n")
    assert "(job em execução: 0c3-11-treino, desde 07:05)" in mensagem_llm_indisponivel()


def test_job_de_outro_dia_inclui_a_data(fila_rodando: Path) -> None:
    _job(fila_rodando, "treino.job", datetime(2020, 1, 2, 13, 5), "nome=treino\n")
    assert "(job em execução: treino, desde 02/01 13:05)" in mensagem_llm_indisponivel()


def test_sem_job_a_mensagem_e_generica(fila_rodando: Path) -> None:
    (fila_rodando / ".servidor_antes").write_text("x")  # arquivo que não é job
    assert mensagem_llm_indisponivel() == GENERICA
    assert GENERICA.startswith("O modelo local está fora do ar agora")


def test_diretorio_vazio_e_generica(fila_rodando: Path) -> None:
    assert list(fila_rodando.iterdir()) == []
    assert mensagem_llm_indisponivel() == GENERICA


def test_diretorio_ausente_e_generica(fila_rodando: Path) -> None:
    fila_rodando.rmdir()
    assert mensagem_llm_indisponivel() == GENERICA


@pytest.mark.parametrize("erro", [httpx.ConnectError("recusado"), httpx.ConnectTimeout("lento")])
@respx.mock
async def test_pedir_json_traduz_falha_de_conexao(fila_rodando: Path, erro: Exception) -> None:
    _job(fila_rodando, "treino-gpu.job", _hoje_as(10, 15), "nome=treino-gpu\n")
    respx.post(f"{ENDPOINT}/chat/completions").mock(side_effect=erro)

    async with QwenClient(ENDPOINT, "m", max_tentativas=1) as cliente:
        with pytest.raises(QwenIndisponivel) as info:
            await cliente.pedir_json("sistema", "usuario")

    assert str(info.value) == mensagem_llm_indisponivel()
    assert "treino-gpu" in str(info.value)


@pytest.mark.parametrize("com_job", [True, False])
@respx.mock
async def test_resumir_paper_com_llm_recusando_conexao(
    caminho_db: str, fila_rodando: Path, com_job: bool
) -> None:
    if com_job:
        _job(fila_rodando, "treino-gpu.job", _hoje_as(10, 15), "nome=treino-gpu\n")
    with conectar(caminho_db) as conexao:
        gravar(conexao, [_paper()], "calibração")
    respx.get(f"{ENDPOINT}/models").mock(side_effect=httpx.ConnectError("recusado"))

    resposta = await resumir_paper(
        "10.1101/abc", caminho_db=caminho_db, qwen_endpoint=ENDPOINT, qwen_model=MODELO
    )

    assert resposta.resumo is None
    assert resposta.aviso is not None
    assert mensagem_llm_indisponivel() in resposta.aviso
    assert "link original continua" in resposta.aviso
    assert ".." not in resposta.aviso
    if com_job:
        assert "job em execução: treino-gpu, desde 10:15" in resposta.aviso
    else:
        assert GENERICA in resposta.aviso
