"""
football-calendar-sync
Sincroniza os jogos do Sporting CP, do FC Penafiel e do Manchester United
(todas as competições
oficiais listadas na respetiva página do zerozero.pt) com o Google Calendar,
detetando novos jogos e alterações de horário.

Fonte de dados: zerozero.pt (scraping, ver zerozero_scraper.py). Cada equipa
em TEAMS é normalizada para a mesma forma de "match" antes de chegar a
sync(), que trata todos os jogos da mesma maneira independentemente da
equipa de onde vieram.
"""

import os
import sys
import json
import logging
from datetime import datetime, timedelta

import requests
from dotenv import load_dotenv
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

import zerozero_scraper

# Em execução local, lê GOOGLE_CREDENTIALS de um ficheiro .env (procurado na
# pasta atual e nas pastas acima). No GitHub Actions isto não faz nada — não
# há .env no runner, a env var vem dos Secrets.
load_dotenv()

# Os logs usam emojis; a codepage por omissão do terminal do Windows (cp1252)
# não os consegue codificar e o script rebenta com UnicodeEncodeError.
if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Configuração — edita aqui as tuas preferências
# ---------------------------------------------------------------------------

# Equipas seguidas via scraping do zerozero.pt. Cada jogo recebe sempre a
# mesma cor por equipa, independentemente da competição — mais simples do
# que mapear cores por competição, e suficiente para distinguir as equipas
# no calendário.
#
# Cores disponíveis no Google Calendar (1–11):
# 1 lavanda, 2 sálvia, 3 uva, 4 flamingo, 5 banana, 6 tangerina,
# 7 pavão, 8 mirtilos, 9 mirtilo escuro, 10 basil, 11 tomate
TEAMS = [
    {
        "nome": "Sporting",
        "url": "https://www.zerozero.pt/equipa/sporting/jogos",
        "colorId": "2",  # verde
    },
    {
        "nome": "FC Penafiel",
        "url": "https://www.zerozero.pt/equipa/fc-penafiel/30/jogos",
        "colorId": "11",  # tomate
    },
    {
        "nome": "Manchester United",
        "url": "https://www.zerozero.pt/equipa/manchester-united/jogos",
        "colorId": "6",  # tangerina
    },
]

# Estados de jogo a ignorar (já aconteceram ou não vão realizar-se como previsto)
IGNORED_STATUSES = {"FINISHED", "IN_PLAY", "PAUSED", "CANCELLED"}

# Duração estimada de um jogo (minutos)
MATCH_DURATION_MINUTES = 110  # 90 + intervalo

# Lembrete antes do jogo (minutos)
REMINDER_MINUTES = 30

# Ficheiro de estado local
STATE_FILE = "fixtures_state.json"

# Calendário onde criar os eventos. NÃO uses "primary" — isso refere-se ao
# calendário da própria Service Account (que não é visível para ti), não ao
# teu calendário pessoal. Usa o ID do calendário que partilhaste (Fase 2.4):
# para um Google Calendar pessoal, o ID é o teu próprio email da Google.
#
# Calendário dedicado aos jogos, partilhado com quem os quiser ver. A Service
# Account tem de ter acesso a ele ("Fazer alterações aos eventos" nas
# definições de partilha do calendário).
CALENDAR_ID = "f57dd5472060d1c49d2d2d7fa5e0941fbf5995c9ed266429bb7e7f60f8655b64@group.calendar.google.com"

# Calendário onde os eventos eram criados antes de passarem para CALENDAR_ID.
# Entradas do fixtures_state.json sem "calendar_id" estão neste calendário e
# são movidas para CALENDAR_ID por migrate_calendar() na próxima execução.
LEGACY_CALENDAR_ID = "joaof89036@gmail.com"

# ---------------------------------------------------------------------------
# Autenticação Google Calendar
# ---------------------------------------------------------------------------

SCOPES = ["https://www.googleapis.com/auth/calendar"]


def get_calendar_service():
    """Cria e devolve o serviço da Google Calendar API."""
    credentials_json = os.environ.get("GOOGLE_CREDENTIALS")
    if not credentials_json:
        raise EnvironmentError(
            "Variável de ambiente GOOGLE_CREDENTIALS não definida.\n"
            "Deve conter o JSON completo da Service Account."
        )
    credentials_info = json.loads(credentials_json)
    credentials = service_account.Credentials.from_service_account_info(
        credentials_info, scopes=SCOPES
    )
    # Se usares impersonation (domain-wide delegation), descomenta:
    # credentials = credentials.with_subject("o_teu_email@gmail.com")
    return build("calendar", "v3", credentials=credentials)


# ---------------------------------------------------------------------------
# zerozero.pt
# ---------------------------------------------------------------------------

def fetch_matches() -> tuple[list, set]:
    """Vai buscar os próximos jogos das equipas configuradas em TEAMS. Cada
    equipa é isolada num try/except — se o zerozero.pt mudar de estrutura e
    partir o scraping de uma equipa, isso não deve impedir a sincronização
    dos jogos das outras.

    Devolve (jogos, equipas_falhadas): o nome de cada equipa cujo pedido
    falhou vai em equipas_falhadas, para que sync() não apague os eventos
    dessa equipa só porque os jogos dela não vieram nesta execução.

    Um jogo entre duas equipas seguidas (ex: Sporting vs Manchester United)
    aparece nas páginas de ambas com o mesmo id. Fica só a primeira
    ocorrência — a cor é a da equipa que vem primeiro em TEAMS — para não
    haver ids duplicados a alternar a cor do evento em cada execução.
    """
    matches = []
    seen_ids = set()
    failed_teams = set()
    for equipa in TEAMS:
        try:
            team_matches = zerozero_scraper.fetch_team_matches(
                equipa["nome"], equipa["url"], equipa["colorId"]
            )
            for match in team_matches:
                if match["id"] not in seen_ids:
                    seen_ids.add(match["id"])
                    matches.append(match)
        except requests.exceptions.RequestException as e:
            log.error("zerozero.pt: erro ao ir buscar jogos de %s: %s", equipa["nome"], e)
            failed_teams.add(equipa["nome"])
        except Exception as e:
            log.error("zerozero.pt: erro inesperado ao processar %s: %s", equipa["nome"], e)
            failed_teams.add(equipa["nome"])
    return matches, failed_teams


# ---------------------------------------------------------------------------
# Estado local (fixtures_state.json)
# ---------------------------------------------------------------------------

def load_state() -> dict:
    """Carrega o estado guardado. Devolve {} se o ficheiro não existir."""
    if not os.path.exists(STATE_FILE):
        return {}
    with open(STATE_FILE, encoding="utf-8") as f:
        return json.load(f)


def save_state(state: dict):
    """Guarda o estado no ficheiro JSON."""
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)
    log.info("Estado guardado em %s", STATE_FILE)


# ---------------------------------------------------------------------------
# Helpers de data
# ---------------------------------------------------------------------------

def add_duration(iso_date: str) -> str:
    """Adiciona a duração do jogo à data de início e devolve o fim."""
    dt = datetime.fromisoformat(iso_date)
    end = dt + timedelta(minutes=MATCH_DURATION_MINUTES)
    return end.isoformat()


def friendly_date(iso_date: str) -> str:
    dt = datetime.fromisoformat(iso_date)
    return dt.strftime("%d/%m/%Y %H:%M")


# ---------------------------------------------------------------------------
# Google Calendar — operações
# ---------------------------------------------------------------------------

def build_event_body(match: dict) -> dict:
    """Constrói o corpo do evento para a Google Calendar API."""
    home = match["homeTeam"]["name"]
    away = match["awayTeam"]["name"]
    competition_name = match["competition"]["name"]
    matchday = match.get("matchday")
    stage = match.get("stage")
    venue = match.get("venue") or ""
    start_dt = match["utcDate"]

    round_label = f"Jornada {matchday}" if matchday else (stage or "")

    description_lines = [f"🏆 {competition_name}"]
    if round_label:
        description_lines.append(f"🗓️ {round_label}")
    if venue:
        description_lines.append(f"🏟️ {venue}")
    description_lines.append("")
    description_lines.append("Sincronizado automaticamente por football-calendar-sync")

    return {
        "summary": f"⚽ {home} vs {away}",
        "description": "\n".join(description_lines),
        "location": venue,
        "start": {
            "dateTime": start_dt,
            "timeZone": "Europe/Lisbon",
        },
        "end": {
            "dateTime": add_duration(start_dt),
            "timeZone": "Europe/Lisbon",
        },
        "colorId": match.get("colorId", "1"),
        "reminders": {
            "useDefault": False,
            "overrides": [
                {"method": "popup", "minutes": REMINDER_MINUTES},
            ],
        },
    }


def create_calendar_event(service, match: dict) -> str:
    """Cria um evento no Google Calendar e devolve o event_id."""
    body = build_event_body(match)
    event = service.events().insert(calendarId=CALENDAR_ID, body=body).execute()
    event_id = event["id"]
    log.info(
        "✅ CRIADO  [%s] %s — %s",
        friendly_date(match["utcDate"]),
        event["summary"],
        event_id,
    )
    return event_id


def update_calendar_event(service, event_id: str, match: dict):
    """Atualiza um evento existente com a nova data/hora."""
    body = build_event_body(match)
    service.events().update(
        calendarId=CALENDAR_ID, eventId=event_id, body=body
    ).execute()
    log.info(
        "🔄 ATUALIZADO [%s] %s — %s",
        friendly_date(match["utcDate"]),
        body["summary"],
        event_id,
    )


def delete_calendar_event(service, event_id: str, match_id: str):
    """Remove um evento do Google Calendar."""
    try:
        service.events().delete(calendarId=CALENDAR_ID, eventId=event_id).execute()
        log.info("🗑️  REMOVIDO  match_id=%s event_id=%s", match_id, event_id)
    except HttpError as e:
        if e.resp.status == 410:
            log.warning("Evento %s já não existe no calendário (410 Gone)", event_id)
        else:
            raise


# ---------------------------------------------------------------------------
# Lógica de sincronização principal
# ---------------------------------------------------------------------------

def check_calendar_access(service):
    """Falha cedo se a Service Account não tiver acesso a CALENDAR_ID.

    Sem isto, a falta de partilha apareceria como 404 em cada operação, e
    migrate_calendar() confundiria esse 404 com "evento já não existe",
    esquecendo eventos que continuam no calendário antigo (e que seriam
    depois duplicados).
    """
    try:
        service.calendars().get(calendarId=CALENDAR_ID).execute()
    except HttpError as e:
        raise RuntimeError(
            f"Sem acesso ao calendário {CALENDAR_ID} (HTTP {e.resp.status}). Partilha-o com a "
            "Service Account com a permissão 'Fazer alterações aos eventos'."
        ) from e


def migrate_calendar(state: dict, service) -> set:
    """Move para CALENDAR_ID os eventos que estão noutro calendário (ex:
    depois de mudar CALENDAR_ID). events.move mantém o event_id, por isso
    não há duplicados nem eventos recriados; a cor perde-se no move e é
    reaplicada a seguir.

    Devolve os ids de jogo que não foi possível mover nesta execução: sync()
    deixa-os em paz (atualizar/apagar em CALENDAR_ID daria 404 e levaria a
    recriar o evento, ficando duplicado no calendário antigo). A próxima
    execução volta a tentar.
    """
    not_migrated = set()
    for mid, entry in list(state.items()):
        source = entry.get("calendar_id", LEGACY_CALENDAR_ID)
        if source == CALENDAR_ID:
            continue
        try:
            service.events().move(
                calendarId=source, eventId=entry["event_id"], destination=CALENDAR_ID
            ).execute()
            entry["calendar_id"] = CALENDAR_ID
            # O move perde o colorId do evento (fica com a cor do calendário
            # de destino), por isso volta a aplicar-se a cor da equipa.
            if entry.get("colorId"):
                service.events().patch(
                    calendarId=CALENDAR_ID, eventId=entry["event_id"],
                    body={"colorId": entry["colorId"]},
                ).execute()
            log.info("📦 MOVIDO   match_id=%s event_id=%s → %s", mid, entry["event_id"], CALENDAR_ID)
        except HttpError as e:
            if e.resp.status in (404, 410):
                # O evento já não existe no calendário antigo: esquece-o,
                # e sync() cria-o de novo em CALENDAR_ID se o jogo ainda vier.
                log.warning("Evento %s não encontrado em %s — será recriado", entry["event_id"], source)
                del state[mid]
            else:
                log.error("Erro ao mover evento do jogo %s: %s", mid, e)
                not_migrated.add(mid)
        except Exception as e:
            log.error("Erro ao mover evento do jogo %s: %s", mid, e)
            not_migrated.add(mid)
    return not_migrated


def sync(matches: list, state: dict, service, failed_teams: set = frozenset()) -> dict:
    """
    Compara os jogos obtidos com o estado guardado e sincroniza o Google Calendar.

    Casos tratados:
    - Novo jogo encontrado       → cria evento + guarda no estado
    - Horário alterado           → atualiza evento
    - Jogo cancelado/desapareceu → remove evento + limpa estado

    failed_teams: nomes (como em TEAMS) das equipas cujo scraping falhou
    nesta execução. Os jogos delas não vieram por erro, não por terem sido
    cancelados, por isso os seus eventos não são removidos — ficam para a
    próxima execução decidir.
    """
    not_migrated = migrate_calendar(state, service)

    api_match_ids = set()
    created = updated = deleted = skipped = 0

    for match in matches:
        mid = str(match["id"])
        api_match_ids.add(mid)
        if mid in not_migrated:
            skipped += 1
            continue
        new_date = match["utcDate"]
        status = match["status"]

        # Ignorar jogos já terminados, a decorrer ou cancelados
        if status in IGNORED_STATUSES:
            skipped += 1
            continue

        new_color = match.get("colorId", "1")

        if mid not in state:
            # Jogo novo — criar evento
            try:
                event_id = create_calendar_event(service, match)
                state[mid] = {
                    "calendar_id": CALENDAR_ID,
                    "date": new_date,
                    "colorId": new_color,
                    "event_id": event_id,
                    "home": match["homeTeam"]["name"],
                    "away": match["awayTeam"]["name"],
                    "competition": match["competition"]["id"],
                }
                created += 1
            except Exception as e:
                log.error("Erro ao criar evento para jogo %s: %s", mid, e)

        elif state[mid]["date"] != new_date or state[mid].get("colorId") != new_color:
            # Horário e/ou cor alterados — atualizar evento
            try:
                update_calendar_event(service, state[mid]["event_id"], match)
                state[mid]["date"] = new_date
                state[mid]["colorId"] = new_color
                updated += 1
            except HttpError as e:
                if e.resp.status == 404:
                    log.warning("Evento não encontrado no Calendar, a recriar...")
                    try:
                        event_id = create_calendar_event(service, match)
                        state[mid]["event_id"] = event_id
                        state[mid]["calendar_id"] = CALENDAR_ID
                        state[mid]["date"] = new_date
                        state[mid]["colorId"] = new_color
                        created += 1
                    except Exception as e2:
                        log.error("Erro ao recriar evento para jogo %s: %s", mid, e2)
                else:
                    log.error("Erro ao atualizar evento para jogo %s: %s", mid, e)
            except Exception as e:
                log.error("Erro ao atualizar evento para jogo %s: %s", mid, e)
        else:
            skipped += 1

    # Jogos que desapareceram da fonte (cancelados ou adiados indefinidamente)
    kept = 0
    for mid in list(state.keys()):
        if mid not in api_match_ids:
            if mid in not_migrated:
                continue
            if {state[mid].get("home"), state[mid].get("away")} & failed_teams:
                kept += 1
                continue
            try:
                delete_calendar_event(service, state[mid]["event_id"], mid)
                deleted += 1
                del state[mid]
            except Exception as e:
                # Não apaga do state em caso de falha — assim a próxima
                # execução tenta remover o evento outra vez, em vez de
                # ficar órfão no calendário para sempre.
                log.error("Erro ao remover evento para jogo %s: %s", mid, e)

    if kept:
        log.warning(
            "%d evento(s) de %s mantido(s) sem verificação porque o zerozero.pt falhou para essa(s) equipa(s)",
            kept, ", ".join(sorted(failed_teams)),
        )

    log.info(
        "Sincronização concluída — ✅ criados: %d | 🔄 atualizados: %d | 🗑️  removidos: %d | ⏭️  ignorados: %d",
        created, updated, deleted, skipped,
    )
    return state


# ---------------------------------------------------------------------------
# Ponto de entrada
# ---------------------------------------------------------------------------

def main():
    log.info("=== Football Calendar Sync iniciado ===")

    # 1. Autenticar Google Calendar
    log.info("A autenticar na Google Calendar API...")
    service = get_calendar_service()
    check_calendar_access(service)

    # 2. Carregar estado anterior
    state = load_state()
    log.info("Estado carregado: %d jogos em memória", len(state))

    # 3. Ir buscar jogos ao zerozero.pt
    log.info("A ir buscar jogos ao zerozero.pt...")
    matches, failed_teams = fetch_matches()
    log.info("Total de jogos obtidos: %d", len(matches))

    if not matches:
        log.warning("Nenhum jogo encontrado. A terminar sem alterações.")
        return

    # 4. Sincronizar
    # `state` é atualizado in-place por sync(), por isso guardamo-lo sempre
    # no finally — mesmo que uma exceção interrompa o processo a meio,
    # não perdemos o registo dos eventos já criados/atualizados/removidos
    # (o que evitaria duplicados na próxima execução).
    log.info("A sincronizar com o Google Calendar...")
    try:
        sync(matches, state, service, failed_teams)
    finally:
        save_state(state)

    log.info("=== Concluído ===")


if __name__ == "__main__":
    main()
