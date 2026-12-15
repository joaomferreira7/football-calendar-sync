"""
Testes para a lógica de sincronização em sync.py.

Não tocam em nenhuma API real: o serviço da Google Calendar é um MagicMock
e os "jogos" são dicionários construídos à mão na forma que zerozero_scraper
devolve (ver zerozero_scraper.fetch_team_matches).
"""

from types import SimpleNamespace
from unittest.mock import MagicMock

from googleapiclient.errors import HttpError

import sync


def make_match(match_id, date, status="SCHEDULED", home="Sporting", away="SL Benfica",
                competition_name="Primeira Liga", matchday=1, color_id="10"):
    return {
        "id": match_id,
        "utcDate": date,
        "status": status,
        "matchday": matchday,
        "stage": "REGULAR_SEASON",
        "venue": "",
        "homeTeam": {"name": home},
        "awayTeam": {"name": away},
        "competition": {"id": f"zz-{competition_name}", "name": competition_name},
        "colorId": color_id,
    }


def make_service(insert_id="evt_new"):
    """MagicMock que imita o objeto `service` da Google Calendar API."""
    service = MagicMock()
    service.events.return_value.insert.return_value.execute.return_value = {
        "id": insert_id,
        "summary": "⚽ Jogo",
    }
    service.events.return_value.update.return_value.execute.return_value = {
        "summary": "⚽ Jogo atualizado",
    }
    service.events.return_value.delete.return_value.execute.return_value = {}
    return service


def http_error(status):
    resp = SimpleNamespace(status=status, reason="error")
    return HttpError(resp=resp, content=b"{}")


def test_creates_event_for_new_match():
    service = make_service(insert_id="evt_123")
    matches = [make_match("m1", "2026-03-22T21:15:00Z")]
    state = {}

    sync.sync(matches, state, service)

    service.events.return_value.insert.assert_called_once()
    assert state["m1"]["event_id"] == "evt_123"
    assert state["m1"]["date"] == "2026-03-22T21:15:00Z"


def test_skips_match_already_in_state_with_same_date():
    service = make_service()
    matches = [make_match("m1", "2026-03-22T21:15:00Z")]
    state = {"m1": {"date": "2026-03-22T21:15:00Z", "colorId": "10", "event_id": "evt_old",
                     "home": "Sporting CP", "away": "SL Benfica", "competition": 2017}}

    sync.sync(matches, state, service)

    service.events.return_value.insert.assert_not_called()
    service.events.return_value.update.assert_not_called()


def test_updates_event_when_date_changes():
    service = make_service()
    matches = [make_match("m1", "2026-03-23T18:00:00Z")]
    state = {"m1": {"date": "2026-03-22T21:15:00Z", "event_id": "evt_old",
                     "home": "Sporting CP", "away": "SL Benfica", "competition": 2017}}

    sync.sync(matches, state, service)

    service.events.return_value.update.assert_called_once()
    call_kwargs = service.events.return_value.update.call_args.kwargs
    assert call_kwargs["eventId"] == "evt_old"
    assert state["m1"]["date"] == "2026-03-23T18:00:00Z"


def test_recreates_event_when_update_target_is_gone():
    service = make_service(insert_id="evt_recreated")
    service.events.return_value.update.return_value.execute.side_effect = http_error(404)
    matches = [make_match("m1", "2026-03-23T18:00:00Z")]
    state = {"m1": {"date": "2026-03-22T21:15:00Z", "event_id": "evt_deleted",
                     "home": "Sporting CP", "away": "SL Benfica", "competition": 2017}}

    sync.sync(matches, state, service)

    service.events.return_value.insert.assert_called_once()
    assert state["m1"]["event_id"] == "evt_recreated"
    assert state["m1"]["date"] == "2026-03-23T18:00:00Z"


def test_deletes_event_for_match_no_longer_in_api():
    service = make_service()
    state = {"m1": {"date": "2026-03-22T21:15:00Z", "event_id": "evt_old",
                     "home": "Sporting CP", "away": "SL Benfica", "competition": 2017}}

    sync.sync([], state, service)

    service.events.return_value.delete.assert_called_once()
    assert "m1" not in state


def test_keeps_match_in_state_when_delete_fails():
    service = make_service()
    service.events.return_value.delete.return_value.execute.side_effect = RuntimeError("network blip")
    state = {"m1": {"date": "2026-03-22T21:15:00Z", "event_id": "evt_old",
                     "home": "Sporting CP", "away": "SL Benfica", "competition": 2017}}

    sync.sync([], state, service)

    # Não foi possível remover — tem de continuar no state para se tentar
    # de novo na próxima execução, em vez de ficar órfão no calendário.
    assert "m1" in state


def test_ignores_finished_matches():
    service = make_service()
    matches = [make_match("m1", "2026-03-22T21:15:00Z", status="FINISHED")]
    state = {}

    sync.sync(matches, state, service)

    service.events.return_value.insert.assert_not_called()
    assert "m1" not in state


def test_creation_failure_does_not_crash_the_whole_batch():
    service = make_service()
    service.events.return_value.insert.return_value.execute.side_effect = [
        RuntimeError("boom"),
        {"id": "evt_ok", "summary": "⚽ Jogo"},
    ]
    matches = [
        make_match("broken", "2026-03-22T21:15:00Z"),
        make_match("fine", "2026-03-23T21:15:00Z"),
    ]
    state = {}

    sync.sync(matches, state, service)

    assert "broken" not in state
    assert state["fine"]["event_id"] == "evt_ok"


def test_build_event_body_uses_match_color_and_summary():
    match = make_match("m1", "2026-03-22T21:15:00Z", color_id="5")

    body = sync.build_event_body(match)

    assert body["summary"] == "⚽ Sporting vs SL Benfica"
    assert body["colorId"] == "5"


def test_build_event_body_falls_back_to_default_color_when_missing():
    match = make_match("m1", "2026-03-22T21:15:00Z")
    del match["colorId"]

    body = sync.build_event_body(match)

    assert body["colorId"] == "1"


def test_fetch_matches_dedupes_match_between_two_followed_teams(monkeypatch):
    # Sporting vs Manchester United aparece nas páginas de ambas as equipas
    # com o mesmo id; deve ficar só uma vez, com a cor da primeira em TEAMS.
    monkeypatch.setattr(sync, "TEAMS", [
        {"nome": "Sporting", "url": "u1", "colorId": "2"},
        {"nome": "Manchester United", "url": "u2", "colorId": "6"},
    ])
    pages = {
        "u1": [make_match("zz-1", "2026-11-04T20:00:00+00:00", away="Manchester United", color_id="2"),
               make_match("zz-2", "2026-11-08T18:00:00+00:00", color_id="2")],
        "u2": [make_match("zz-1", "2026-11-04T20:00:00+00:00", away="Manchester United", color_id="6"),
               make_match("zz-3", "2026-11-09T16:30:00+00:00", home="Manchester United",
                          away="Liverpool", color_id="6")],
    }
    monkeypatch.setattr(sync.zerozero_scraper, "fetch_team_matches",
                        lambda nome, url, color_id: pages[url])

    matches, failed = sync.fetch_matches()

    assert [m["id"] for m in matches] == ["zz-1", "zz-2", "zz-3"]
    assert matches[0]["colorId"] == "2"
    assert failed == set()


def test_fetch_matches_reports_failed_team_and_keeps_the_others(monkeypatch):
    monkeypatch.setattr(sync, "TEAMS", [
        {"nome": "Sporting", "url": "u1", "colorId": "2"},
        {"nome": "FC Penafiel", "url": "u2", "colorId": "11"},
    ])

    def fake_fetch(nome, url, color_id):
        if url == "u2":
            raise sync.requests.exceptions.ReadTimeout("timed out")
        return [make_match("zz-1", "2026-11-08T18:00:00+00:00", color_id="2")]

    monkeypatch.setattr(sync.zerozero_scraper, "fetch_team_matches", fake_fetch)

    matches, failed = sync.fetch_matches()

    assert [m["id"] for m in matches] == ["zz-1"]
    assert failed == {"FC Penafiel"}


def test_does_not_delete_events_of_team_whose_scraping_failed():
    service = MagicMock()
    state = {
        "zz-1": {"date": "2026-11-08T18:00:00+00:00", "event_id": "evt-sp",
                 "home": "Sporting", "away": "SL Benfica", "competition": "zz-Liga"},
        "zz-2": {"date": "2026-11-09T15:00:00+00:00", "event_id": "evt-pf",
                 "home": "Leixões", "away": "FC Penafiel", "competition": "zz-Liga 2"},
    }

    # Só vieram jogos de outras equipas: o Sporting (que não falhou) perdeu o
    # zz-1 e deve ser removido; o Penafiel falhou, por isso o zz-2 fica.
    result = sync.sync([], state, service, failed_teams={"FC Penafiel"})

    service.events().delete.assert_called_once_with(calendarId=sync.CALENDAR_ID, eventId="evt-sp")
    assert "zz-1" not in result
    assert result["zz-2"]["event_id"] == "evt-pf"


def test_new_events_are_created_in_target_calendar_and_recorded_in_state():
    service = make_service(insert_id="evt_123")

    state = sync.sync([make_match("m1", "2026-03-22T21:15:00Z")], {}, service)

    assert service.events.return_value.insert.call_args.kwargs["calendarId"] == sync.CALENDAR_ID
    assert state["m1"]["calendar_id"] == sync.CALENDAR_ID


def test_migrates_legacy_events_to_target_calendar_without_recreating():
    service = make_service()
    matches = [make_match("m1", "2026-03-22T21:15:00Z")]
    state = {"m1": {"date": "2026-03-22T21:15:00Z", "colorId": "10", "event_id": "evt_old",
                    "home": "Sporting", "away": "SL Benfica", "competition": "zz-Liga"}}

    sync.sync(matches, state, service)

    service.events.return_value.move.assert_called_once_with(
        calendarId=sync.LEGACY_CALENDAR_ID, eventId="evt_old", destination=sync.CALENDAR_ID)
    service.events.return_value.insert.assert_not_called()
    assert state["m1"]["event_id"] == "evt_old"
    assert state["m1"]["calendar_id"] == sync.CALENDAR_ID
    # o move perde a cor, por isso tem de ser reaplicada
    service.events.return_value.patch.assert_called_once_with(
        calendarId=sync.CALENDAR_ID, eventId="evt_old", body={"colorId": "10"})


def test_does_not_move_events_already_in_target_calendar():
    service = make_service()
    matches = [make_match("m1", "2026-03-22T21:15:00Z")]
    state = {"m1": {"calendar_id": sync.CALENDAR_ID, "date": "2026-03-22T21:15:00Z",
                    "colorId": "10", "event_id": "evt_1", "home": "Sporting",
                    "away": "SL Benfica", "competition": "zz-Liga"}}

    sync.sync(matches, state, service)

    service.events.return_value.move.assert_not_called()


def test_failed_move_leaves_event_untouched_for_next_run():
    # Ex: Service Account ainda sem acesso ao calendário de destino (403).
    service = make_service()
    service.events.return_value.move.return_value.execute.side_effect = http_error(403)
    matches = [make_match("m1", "2026-04-01T20:00:00Z")]  # data mudou
    state = {"m1": {"date": "2026-03-22T21:15:00Z", "colorId": "10", "event_id": "evt_old",
                    "home": "Sporting", "away": "SL Benfica", "competition": "zz-Liga"},
             "m2": {"date": "2026-03-29T21:15:00Z", "colorId": "10", "event_id": "evt_gone",
                    "home": "Sporting", "away": "FC Porto", "competition": "zz-Liga"}}

    result = sync.sync(matches, state, service)

    service.events.return_value.update.assert_not_called()
    service.events.return_value.insert.assert_not_called()
    service.events.return_value.delete.assert_not_called()
    assert "calendar_id" not in result["m1"]
    assert "m2" in result


def test_event_missing_from_legacy_calendar_is_recreated_in_target_calendar():
    service = make_service(insert_id="evt_new")
    service.events.return_value.move.return_value.execute.side_effect = http_error(404)
    matches = [make_match("m1", "2026-03-22T21:15:00Z")]
    state = {"m1": {"date": "2026-03-22T21:15:00Z", "colorId": "10", "event_id": "evt_old",
                    "home": "Sporting", "away": "SL Benfica", "competition": "zz-Liga"}}

    result = sync.sync(matches, state, service)

    assert result["m1"]["event_id"] == "evt_new"
    assert result["m1"]["calendar_id"] == sync.CALENDAR_ID


def test_check_calendar_access_fails_without_permission():
    service = MagicMock()
    service.calendars.return_value.get.return_value.execute.side_effect = http_error(404)

    try:
        sync.check_calendar_access(service)
    except RuntimeError as e:
        assert sync.CALENDAR_ID in str(e)
    else:
        raise AssertionError("devia ter falhado")
