import io
import json
import os
import shutil
from datetime import datetime, timedelta
from pathlib import Path
import chess.engine
import chess.pgn
import requests
from dotenv import load_dotenv
from google import genai
from google.genai import types

# Carrega as variáveis do arquivo .env na mesma pasta do script
BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

USERNAME = os.getenv("CHESS_USERNAME")
if not USERNAME:
    raise ValueError("CHESS_USERNAME não encontrado no arquivo .env")

STOCKFISH_PATH = shutil.which("stockfish") or "/opt/homebrew/bin/stockfish"
TIME_CLASS = "rapid"
MIN_CP_LOSS = 150
OUTPUT_DIR = BASE_DIR / "relatorios_xadrez"

HEADERS = {"User-Agent": f"ChessGeminiCoach/1.0 (username: {USERNAME})"}


def get_last_3_months_urls(username: str) -> list[str]:
    resp = requests.get(
        f"https://api.chess.com/pub/player/{username}/games/archives",
        headers=HEADERS,
        timeout=15,
    )
    resp.raise_for_status()
    return resp.json().get("archives", [])[-3:]


def fetch_games(archive_urls: list[str]) -> list[dict]:
    games = []
    cutoff = datetime.now() - timedelta(days=90)
    for url in archive_urls:
        data = requests.get(url, headers=HEADERS, timeout=15).json()
        for g in data.get("games", []):
            end_time = datetime.fromtimestamp(g.get("end_time", 0))
            if end_time >= cutoff and g.get("time_class") == TIME_CLASS and "pgn" in g:
                games.append(g)
    return games


def analyze_with_stockfish(games: list[dict]) -> dict:
    summary = {
        "player": USERNAME,
        "period": "Últimos 90 dias",
        "time_class": TIME_CLASS,
        "total_games": len(games),
        "wins": 0,
        "losses": 0,
        "draws": 0,
        "openings": {},
        "critical_mistakes": [],
    }

    with chess.engine.SimpleEngine.popen_uci(STOCKFISH_PATH) as engine:
        engine.configure({"Threads": 4})

        for g in games:
            pgn = chess.pgn.read_game(io.StringIO(g["pgn"]))
            if not pgn:
                continue

            is_white = pgn.headers.get("White", "").lower() == USERNAME.lower()
            color = chess.WHITE if is_white else chess.BLACK
            result = pgn.headers.get("Result", "")
            eco = pgn.headers.get("ECO", "Desconhecida")
            opening_name = pgn.headers.get("ECOUrl", "").split("/")[-1] or eco

            if (is_white and result == "1-0") or (not is_white and result == "0-1"):
                summary["wins"] += 1
                outcome_key = "wins"
            elif result == "1/2-1/2":
                summary["draws"] += 1
                outcome_key = "draws"
            else:
                summary["losses"] += 1
                outcome_key = "losses"

            op_key = f"{opening_name} ({'Brancas' if is_white else 'Pretas'})"
            op_stats = summary["openings"].setdefault(
                op_key, {"games": 0, "wins": 0, "losses": 0, "draws": 0}
            )
            op_stats["games"] += 1
            op_stats[outcome_key] += 1

            board = pgn.board()
            prev_eval = 20

            for move_num, move in enumerate(pgn.mainline_moves(), start=1):
                fen_before = board.fen()
                san_move = board.san(move)
                turn = board.turn
                board.push(move)

                if turn == color:
                    info = engine.analyse(board, chess.engine.Limit(depth=12))
                    score = info["score"].white().score(mate_score=10000)
                    if score is None:
                        continue

                    cp_loss = (prev_eval - score) if is_white else (score - prev_eval)

                    if cp_loss >= MIN_CP_LOSS:
                        board.pop()
                        best_info = engine.analyse(board, chess.engine.Limit(depth=12))
                        best_move = (
                            board.san(best_info["pv"][0])
                            if best_info.get("pv")
                            else "N/A"
                        )
                        board.push(move)

                        phase = (
                            "Abertura"
                            if move_num <= 20
                            else ("Meio-jogo" if move_num <= 60 else "Final")
                        )
                        summary["critical_mistakes"].append(
                            {
                                "opening": op_key,
                                "phase": phase,
                                "move_number": (move_num + 1) // 2,
                                "played": san_move,
                                "best_move": best_move,
                                "cp_loss": cp_loss,
                                "fen_before": fen_before,
                            }
                        )
                    prev_eval = score
                else:
                    info = engine.analyse(board, chess.engine.Limit(depth=10))
                    score = info["score"].white().score(mate_score=10000)
                    if score is not None:
                        prev_eval = score

    summary["critical_mistakes"].sort(key=lambda x: x["cp_loss"], reverse=True)
    summary["critical_mistakes"] = summary["critical_mistakes"][:45]
    return summary


def generate_gemini_coaching(report: dict) -> str:
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        raise ValueError("GEMINI_API_KEY não encontrada no arquivo .env")

    client = genai.Client(api_key=api_key)

    system_instruction = (
        "Você é um Grande Mestre e treinador de xadrez especializado em evolução de rating "
        "de jogadores intermediários (faixa 1100-1500 para 1800-2000). "
        "Seja direto, técnico, cirúrgico e baseie todas as afirmações exclusivamente nos dados fornecidos."
    )

    report_json = json.dumps(report, ensure_ascii=False, indent=2)

    prompt = (
        "Analise os dados consolidados das minhas últimas partidas (90 dias) no Chess.com.\n"
        "Observe que cada erro crítico já traz o lance jogado (`played`), o melhor lance apontado pelo Stockfish (`best_move`), "
        "a perda em centipawns (`cp_loss`) e o `fen_before`.\n\n"
        "Gere um relatório estruturado em Markdown contendo:\n\n"
        "1. **Raio-X Estatístico e Padrões de Erro:**\n"
        "   - Em qual fase do jogo (Abertura, Meio-jogo ou Final) estou perdendo mais pontos?\n"
        "   - Analisando a diferença entre `played` e `best_move` nos FENs enviados, quais são os 3 padrões táticos ou posicionais "
        "mais recorrentes nos meus erros (ex: visão de túnel, peças desprotegidas, falhas em cálculo de 2-3 lances, ruptura de peões prematura)? "
        "Cite exemplos reais dos dados (lance + posição).\n\n"
        "2. **Auditoria do Repertório de Aberturas:**\n"
        "   - Avalie meu desempenho nas linhas mais jogadas (especialmente 1. e4 como Escocesa/Italiana e respostas de pretas).\n"
        "   - Aponte onde estou saindo pior da abertura e o conceito estratégico que está faltando nessas estruturas.\n\n"
        "3. **Plano de Treinamento Prático (Ciclo de 4 Semanas):**\n"
        "   - **O que estudar:** Liste os temas exatos (ex: tipos de finais, temas táticos específicos, estruturas de peões) ordenados por impacto no rating.\n"
        "   - **Como estudar (Rotina Semanal):** Defina uma rotina realista dividindo tempo entre prática deliberada (puzzles temáticos sem adivinhar), "
        "partidas lentas/rápidas e revisão pós-jogo.\n\n"
        f"Dados das partidas:\n{report_json}"
    )

    response = client.models.generate_content(
        model="gemini-3.8-flash",
        contents=prompt,
        config=types.GenerateContentConfig(
            system_instruction=system_instruction,
            temperature=0.3,
        ),
    )
    
    return response.text


if __name__ == "__main__":
    print(f"1/3 Baixando partidas de {USERNAME} no Chess.com...")
    urls = get_last_3_months_urls(USERNAME)
    games = fetch_games(urls)
    print(f"    {len(games)} partidas encontradas nos últimos 90 dias.")

    print("2/3 Processando lances críticos com Stockfish...")
    report = analyze_with_stockfish(games)

    print("3/3 Enviando relatório para o Gemini...")
    coaching_md = generate_gemini_coaching(report)

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    today_str = datetime.now().strftime("%Y-%m-%d")
    output_file = OUTPUT_DIR / f"Diagnostico_Xadrez_{today_str}.md"

    with open(output_file, "w", encoding="utf-8") as f:
        f.write(coaching_md)

    print(f"Concluído! Plano de estudo salvo em: {output_file}")