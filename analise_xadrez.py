import io
import json
import os
import shutil
import time
from datetime import datetime, timedelta
from pathlib import Path
import chess.engine
import chess.pgn
import requests
from dotenv import load_dotenv
from google import genai
from google.genai import errors, types

# Carrega variáveis do .env
BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

USERNAME = os.getenv("CHESS_USERNAME")
if not USERNAME:
    raise ValueError("CHESS_USERNAME não encontrado no arquivo .env")

STOCKFISH_PATH = shutil.which("stockfish") or "/opt/homebrew/bin/stockfish"
TIME_CLASS = "rapid"
MIN_CP_LOSS = 150

OUTPUT_DIR = BASE_DIR / "relatorios_xadrez"
DATA_DIR = BASE_DIR / "data"
CACHE_FILE = DATA_DIR / "analyzed_games.json"
HISTORY_FILE = DATA_DIR / "coaching_history.json"
REPORT_CACHE_FILE = DATA_DIR / "last_report.json"

HEADERS = {"User-Agent": f"ChessGeminiCoach/1.0 (username: {USERNAME})"}


def load_json(path: Path, default):
    if path.exists():
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    return default


def save_json(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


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


def analyze_single_game(g: dict, engine: chess.engine.SimpleEngine) -> dict | None:
    pgn = chess.pgn.read_game(io.StringIO(g["pgn"]))
    if not pgn:
        return None

    is_white = pgn.headers.get("White", "").lower() == USERNAME.lower()
    color = chess.WHITE if is_white else chess.BLACK
    result = pgn.headers.get("Result", "")
    eco = pgn.headers.get("ECO", "Desconhecida")
    opening_name = pgn.headers.get("ECOUrl", "").split("/")[-1] or eco
    game_url = g.get("url", "")

    player_rating = int(
        pgn.headers.get("WhiteElo" if is_white else "BlackElo", 0) or 0
    )

    if (is_white and result == "1-0") or (not is_white and result == "0-1"):
        outcome = "wins"
    elif result == "1/2-1/2":
        outcome = "draws"
    else:
        outcome = "losses"

    op_key = f"{opening_name} ({'Brancas' if is_white else 'Pretas'})"
    mistakes = []
    board = pgn.board()
    prev_eval = 20

    for move_num, move in enumerate(pgn.mainline_moves(), start=1):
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
                    board.san(best_info["pv"][0]) if best_info.get("pv") else "N/A"
                )
                board.push(move)

                phase = (
                    "Abertura"
                    if move_num <= 20
                    else ("Meio-jogo" if move_num <= 60 else "Final")
                )
                # O parâmetro ?move=move_num abre o Chess.com exatamente no lance (ply)
                direct_link = f"{game_url}?move={move_num}" if game_url else ""

                mistakes.append(
                    {
                        "opening": op_key,
                        "phase": phase,
                        "move_number": (move_num + 1) // 2,
                        "played": san_move,
                        "best_move": best_move,
                        "cp_loss": cp_loss,
                        "game_url": direct_link,
                    }
                )
            prev_eval = score
        else:
            info = engine.analyse(board, chess.engine.Limit(depth=10))
            score = info["score"].white().score(mate_score=10000)
            if score is not None:
                prev_eval = score

    return {
        "url": game_url,
        "end_time": g["end_time"],
        "rating": player_rating,
        "outcome": outcome,
        "opening": op_key,
        "mistakes": mistakes,
    }


def build_90_day_report(games: list[dict]) -> dict:
    cache: dict = load_json(CACHE_FILE, {})
    new_games = [g for g in games if g["url"] not in cache]

    print(
        f"    Cache: {len(games) - len(new_games)} partidas já analisadas | {len(new_games)} novas para processar."
    )

    if new_games:
        with chess.engine.SimpleEngine.popen_uci(STOCKFISH_PATH) as engine:
            engine.configure({"Threads": 4})
            for idx, g in enumerate(new_games, start=1):
                parsed = analyze_single_game(g, engine)
                if parsed:
                    cache[g["url"]] = parsed
                if idx % 10 == 0 or idx == len(new_games):
                    print(f"    Progresso Stockfish: {idx}/{len(new_games)}")

        save_json(CACHE_FILE, cache)

    active_urls = {g["url"] for g in games}
    window_records = [cache[url] for url in active_urls if url in cache]
    window_records.sort(key=lambda x: x["end_time"])

    current_rating = window_records[-1]["rating"] if window_records else 0
    start_rating = window_records[0]["rating"] if window_records else 0

    summary = {
        "player": USERNAME,
        "period": "Últimos 90 dias",
        "time_class": TIME_CLASS,
        "rating_start_90d": start_rating,
        "rating_current": current_rating,
        "total_games": len(window_records),
        "new_games_since_last_run": len(new_games),
        "wins": 0,
        "losses": 0,
        "draws": 0,
        "openings": {},
        "critical_mistakes": [],
    }

    for rec in window_records:
        summary[rec["outcome"]] += 1
        op_stats = summary["openings"].setdefault(
            rec["opening"], {"games": 0, "wins": 0, "losses": 0, "draws": 0}
        )
        op_stats["games"] += 1
        op_stats[rec["outcome"]] += 1
        summary["critical_mistakes"].extend(rec["mistakes"])

    summary["critical_mistakes"].sort(key=lambda x: x["cp_loss"], reverse=True)
    summary["critical_mistakes"] = summary["critical_mistakes"][:45]

    save_json(REPORT_CACHE_FILE, summary)
    return summary


def generate_gemini_coaching(report: dict, max_retries: int = 5) -> str:
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        raise ValueError("GEMINI_API_KEY não encontrada no arquivo .env")

    client = genai.Client(api_key=api_key)
    history: list = load_json(HISTORY_FILE, [])

    system_instruction = (
        "Você é um Grande Mestre e treinador de xadrez especializado em evolução de rating "
        "de jogadores intermediários (faixa 1100-1500 para 1800-2000). "
        "Seja direto, técnico, cirúrgico e baseie todas as afirmações exclusivamente nos dados fornecidos. "
        "Sempre inclua os links clicáveis (`game_url`) das partidas ao citar exemplos de erros."
    )

    report_json = json.dumps(report, ensure_ascii=False, indent=2)
    history_json = (
        json.dumps(history[-3:], ensure_ascii=False, indent=2)
        if history
        else "Nenhum histórico anterior (primeira avaliação)."
    )

    prompt = (
        "Analise os dados consolidados das minhas últimas partidas (90 dias) no Chess.com e compare com minhas avaliações anteriores.\n"
        "Cada erro crítico traz o lance jogado (`played`), o melhor lance apontado pelo Stockfish (`best_move`), "
        "a perda em centipawns (`cp_loss`) e o link direto para o momento do erro (`game_url`).\n\n"
        "Gere um relatório estruturado em Markdown contendo:\n\n"
        "1. **Evolução e Comparativo com Avaliações Anteriores:**\n"
        "   - Compare meu rating, taxa de vitória e reincidência de erros em relação ao histórico enviado abaixo.\n"
        "   - Houve melhora real nos pontos fracos apontados anteriormente ou os mesmos padrões persistem?\n\n"
        "2. **Raio-X Estatístico e Padrões de Erro Atuais:**\n"
        "   - Em qual fase do jogo (Abertura, Meio-jogo ou Final) estou perdendo mais pontos?\n"
        "   - Analisando `played` vs `best_move`, quais são os 3 padrões táticos ou posicionais mais recorrentes agora? "
        "Cite exemplos reais formatados com o link clicável do Chess.com (ex: `[Lance 14: Cxe5 vs O-O](game_url)`).\n\n"
        "3. **Auditoria do Repertório de Aberturas:**\n"
        "   - Avalie meu desempenho nas linhas mais jogadas e aponte onde estou saindo pior da abertura.\n\n"
        "4. **Plano de Treinamento Ajustado (Próximo Ciclo):**\n"
        "   - **O que estudar:** Temas prioritários ordenados por impacto no rating.\n"
        "   - **Como estudar:** Rotina semanal prática.\n\n"
        f"### Histórico de Avaliações Anteriores (até 3 últimas):\n{history_json}\n\n"
        f"### Dados Consolidados Atuais (90 dias):\n{report_json}"
    )

    # Loop com retry e backoff exponencial para erros 503/429
    for attempt in range(1, max_retries + 1):
        try:
            response = client.models.generate_content(
                model="gemini-3.8-flash",
                contents=prompt,
                config=types.GenerateContentConfig(
                    system_instruction=system_instruction,
                    temperature=0.3,
                ),
            )
            coaching_text = response.text
            break
        except errors.ServerError as e:
            if attempt == max_retries:
                raise
            wait_seconds = 15 * (2 ** (attempt - 1))  # 15s, 30s, 60s, 120s
            print(
                f"    [Aviso] Servidor do Gemini sobrecarregado (Erro {e.code}). "
                f"Tentativa {attempt}/{max_retries}. Aguardando {wait_seconds}s..."
            )
            time.sleep(wait_seconds)
        except errors.ClientError as e:
            if e.code == 429 and attempt < max_retries:
                wait_seconds = 20 * attempt
                print(
                    f"    [Aviso] Limite de taxa atingido (429). Aguardando {wait_seconds}s..."
                )
                time.sleep(wait_seconds)
            else:
                raise

    history.append(
        {
            "date": datetime.now().strftime("%Y-%m-%d"),
            "rating_current": report["rating_current"],
            "total_games_90d": report["total_games"],
            "new_games_analyzed": report["new_games_since_last_run"],
            "record": f"{report['wins']}W-{report['losses']}L-{report['draws']}D",
            "coaching_summary": coaching_text[:1800],
        }
    )
    save_json(HISTORY_FILE, history)

    return coaching_text


if __name__ == "__main__":
    print(f"1/3 Baixando partidas de {USERNAME} no Chess.com...")
    urls = get_last_3_months_urls(USERNAME)
    games = fetch_games(urls)
    print(f"    {len(games)} partidas encontradas na janela de 90 dias.")

    print("2/3 Processando partidas inéditas com Stockfish...")
    report = build_90_day_report(games)

    if report["new_games_since_last_run"] == 0 and HISTORY_FILE.exists():
        print(
            "Nenhuma partida nova desde a última análise. Encerrando sem gastar tokens da API."
        )
    else:
        print("3/3 Enviando relatório e histórico evolutivo para o Gemini...")
        coaching_md = generate_gemini_coaching(report)

        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        today_str = datetime.now().strftime("%Y-%m-%d")
        output_file = OUTPUT_DIR / f"Diagnostico_Xadrez_{today_str}.md"

        with open(output_file, "w", encoding="utf-8") as f:
            f.write(coaching_md)

        print(f"Concluído! Plano de estudo salvo em: {output_file}")