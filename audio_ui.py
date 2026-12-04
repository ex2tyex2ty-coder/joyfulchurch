from __future__ import annotations

import hmac
import secrets
import time
import uuid
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo

import streamlit as st
from streamlit.components.v1 import declare_component

from audio_requests import AudioAccessError, AudioStore, AudioError
import audio_realtime
from audio_sync import accept_event, read_snapshot, transport_healthy
from audio_profiles import GROUPS, INSTRUMENTS, CUSTOM_INSTRUMENT, selected_instrument, request_groups, request_sender
from audio_chat_ui import chat_thread
from audio_alerts import desk_alerts
from audio_entry_links import entry_links_panel
from config import APP_VERSION


_identity_path = Path(__file__).parent / "sound_identity"
_identity_component = declare_component("sound_identity", path=str(_identity_path)) if _identity_path.exists() else None
_realtime_path = Path(__file__).parent / "sound_realtime"
_realtime_component = declare_component("sound_realtime", path=str(_realtime_path)) if _realtime_path.exists() else None


LABELS = {"PENDING":"엔지니어 확인 대기", "ACK":"엔지니어 확인 · 조정 중", "DONE":"조정 완료 · 소리를 확인해 주세요", "CLOSED":"확인 완료", "CANCELLED":"취소", "EXPIRED":"예배 종료"}


def instrument_picker(prefix, current=""):
    options = [*INSTRUMENTS, CUSTOM_INSTRUMENT]
    initial = current if current in INSTRUMENTS else (CUSTOM_INSTRUMENT if current else INSTRUMENTS[0])
    preset = st.selectbox("내 악기", options, index=options.index(initial), key=f"{prefix}_instrument")
    custom = ""
    if preset == CUSTOM_INSTRUMENT:
        custom = st.text_input("악기 이름 직접 입력", value=current if current not in INSTRUMENTS else "",
            max_chars=30, placeholder="예: 바이올린, 전자드럼", key=f"{prefix}_instrument_custom")
    return preset, custom


def secret(name):
    try:
        return str(st.secrets[name]).strip()
    except (KeyError, FileNotFoundError):
        return ""


def ensure_current_store(store):
    required=("rooms_for_desk","my_conversation","conversations","conversation_action","conversation_stamp","delete_room")
    if not all(callable(getattr(store,name,None)) for name in required):
        raise AudioError("[U01] 이전 버전의 음향 기능이 남아 있어요. 최신 ZIP 내부 파일을 모두 업로드한 뒤 Streamlit에서 Reboot해 주세요. 기존 데이터와 Secrets는 지우지 마세요.")
    return store


@st.cache_resource(show_spinner=False)
def _store_for_version(url, release):
    # The release participates in the cache key. Previously only the URL did,
    # so an old AudioStore instance could survive a UI/schema update.
    store = AudioStore(url)
    ensure_current_store(store)
    store.setup()
    return store


def store_for(url):
    return ensure_current_store(_store_for_version(url,APP_VERSION))


def engineer_access():
    return float(st.session_state.get("sound_engineer_until",0)) > time.time()


def stop_cross_page_monitor():
    st.session_state["sound_monitor_enabled"] = False
    st.session_state.pop("sound_monitor_choice", None)


@st.fragment(run_every=5)
def cross_page_sound_alerts():
    """Opt-in desk-only polling outside the sound page; no participant reads."""
    room_id = st.session_state.get("sound_monitor_room")
    if not room_id or not st.session_state.get("sound_monitor_enabled", False):
        return
    if not engineer_access():
        stop_cross_page_monitor()
        st.warning("음향석 로그인이 만료되어 무음 알림 수신이 중단됐어요. 음향 요청에서 다시 로그인해 주세요.")
        return
    try:
        url = secret("AUDIO_DATABASE_URL")
        if not url:
            raise AudioError("음향 저장소 설정을 확인해 주세요.")
        store = store_for(url)
        room, threads = store.conversations(room_id)
        if room["closed"] or room["expires_at"] <= time.time():
            stop_cross_page_monitor()
            st.info("알림 수신 방이 종료됐어요. 음향 요청에서 새 수신 방을 선택해 주세요.")
            return
    except AudioAccessError as exc:
        stop_cross_page_monitor()
        st.info(str(exc))
        return
    except AudioError:
        st.warning("음향 알림 연결을 확인하지 못했습니다. 수신이 지연될 수 있어요. 음향 요청 화면에서 확인해 주세요.")
        return
    st.caption(f"무음 알림 수신 중 · {room['label']} · 이 화면이 열린 동안 약 5초마다 확인")
    desk_alerts(room, threads)


def delete_room_as_desk(store, room_id):
    if not engineer_access():
        raise AudioError("음향석에 다시 로그인한 뒤 삭제해 주세요.")
    store.delete_room(room_id,
        engineer_id=st.session_state.get("sound_engineer_id",""),
        authenticated_until=st.session_state.get("sound_engineer_until",0))


def timestamp(value):
    return datetime.fromtimestamp(value,ZoneInfo("Asia/Seoul")).strftime("%H:%M:%S")


def flash_error(exc):
    st.error(str(exc))


def participant_action(store, token, request, action):
    try:
        store.participant_update(token,request["id"],request["revision"],action)
        st.rerun(scope="fragment")
    except (AudioError, ValueError) as exc:
        flash_error(exc)


@st.fragment
def participant_controls(store, token):
    try:
        person,room,requests = store.mine(token)
    except AudioError as exc:
        st.error("연결 확인 중 · 아래 상태는 최신 상태가 아닐 수 있어요.")
        flash_error(exc)
        return
    closed = bool(room["closed"] or room["expires_at"] <= time.time())
    st.subheader(request_sender(person))
    st.caption(room["label"])
    if person.get("location")=="예배팀":
        st.info("기존 예배팀으로 접속 중이에요. 위 ‘내 정보·복귀코드’에서 싱어 또는 세션을 선택하면 맞는 요청 버튼이 나와요.")
    receipt=st.session_state.get("sound_send_receipt",{})
    if receipt.get("token")==token:
        st.success(f"요청이 저장됐어요 · {receipt['body']}\n\n같은 요청을 다시 누르지 않아도 돼요. 아래 대화에서 처리 상태를 확인하세요.")
    if not closed:
        pending = st.session_state.get("sound_pending_send", {})
        if pending.get("scope") == audio_realtime.digest(token) and pending.get("error"):
            st.warning("전송 완료를 확인하지 못했어요. 아래 내용은 재전송할 수 있도록 보관했습니다.")
            st.text(pending["body"])
            if st.button("이 요청 다시 보내기", key="sound_retry_send", width="stretch"):
                send_request(store, token, pending["body"])
        choices, extra = request_groups(person)
        kids = person.get("location") == "키즈룸"
        st.caption("키즈룸 요청은 음향석에서 확인해요. 같은 요청은 대기 중 한 건으로 묶여요." if kids else "음량 버튼은 내 모니터에서 들리는 소리 조절 요청이에요. 객석 음량이나 특정 악기 조절은 아래 메시지에 적어 주세요.")
        waiting_bodies={r["body"] for r in requests if r["status"] in {"PENDING","ACK"}}
        def buttons(items, offset=0):
            # Pairs preserve priority when mobile columns stack vertically.
            for start in range(0,len(items),2):
                columns=st.columns(2)
                for side,(label,body) in enumerate(items[start:start+2]):
                    if columns[side].button(label,key=f"sound_quick_{offset+start+side}",width="stretch",
                        help="이미 전달한 요청이에요. 아래 대화에서 상태를 확인하세요." if body in waiting_bodies else body):
                        send_request(store,token,body)
        st.caption("자주 쓰는 요청")
        buttons(choices)
        if extra:
            with st.expander("추가 요청 · 장비 점검"):
                buttons(extra,len(choices))
                st.caption("장비를 직접 제어하지 않고 음향석에 요청만 전달해요.")
        with st.expander('직접 요청 쓰기 · 버튼에 없는 요청'):
            with st.form("sound_message",clear_on_submit=True):
                body = st.text_input("직접 요청 쓰기",max_chars=300,placeholder="예: 키즈룸에 담당자 도움이 필요해요" if kids else "예: 제 모니터에서 베이스 소리만 조금 줄여주세요")
                if st.form_submit_button("요청 보내기",type="primary",width="stretch"):
                    send_request(store,token,body)


def refresh_requests_button(key):
    with st.container(key=f"{key}_bar"):
        return st.button("요청·답변 새로고침", icon=":material/refresh:", key=key, type="tertiary")


def participant_live(store, token, snapshot=None, checked_at=None):
    try:
        room,thread = snapshot if snapshot is not None else store.my_conversation(token)
    except AudioError as exc:
        st.error("연결 확인 중 · 아래 상태는 최신 상태가 아닐 수 있어요.")
        flash_error(exc)
        return
    closed = bool(room["closed"] or room["expires_at"] <= time.time())
    st.caption(f"{'종료된 예배방 · 기록 열람' if closed else '대화 기록'} · 마지막 데이터 확인 {timestamp(checked_at or time.time())}")
    st.subheader("음향석과의 대화")
    st.caption(f"처리 대기 {thread['waiting']}건 · 요청과 답변이 시간순으로 이어져요 · 본인과 음향석만 볼 수 있어요")
    chat_thread(room,thread,desk=False,actor=audio_realtime.digest(token),act=lambda action,message="": thread_action(store,room,thread,action,message,token=token))


def thread_action(store,room,thread,action,message="",token=None):
    if token is None and not engineer_access():
        st.error("음향석 접근번호를 다시 확인해 주세요.")
        return
    key="sound_thread_pending_"+thread["person"]["id"]
    pending=st.session_state.get(key)
    actor = audio_realtime.digest(token) if token else st.session_state.get("sound_engineer_id", "")
    if not pending or (pending["action"],pending["message"],pending.get("actor"))!=(action,message,actor):
        pending={"id":uuid.uuid4().hex,"action":action,"message":message,"actor":actor}
        st.session_state[key]=pending
    try:
        store.conversation_action(room["id"],thread["person"]["id"],thread["revision"],action,pending["id"],
            engineer_id=st.session_state.get("sound_engineer_id","") if token is None else "",
            engineer=st.session_state.get("sound_engineer_name","") if token is None else "",message=message,token=token)
        st.session_state.pop(key,None)
        invalidate_sound_views()
        st.rerun()
    except (AudioError,ValueError) as exc:
        pending["error"] = str(exc)
        flash_error(exc)
        if action in {'reply','message'}:
            st.rerun()


def invalidate_sound_views():
    for key in st.session_state:
        if key.startswith("sound_sync_"):
            st.session_state[key]["force"] = True


def send_request(store,token,body):
    # Keep the same id after uncertain network failures; never duplicate on retry.
    pending = st.session_state.get("sound_pending_send")
    scope = audio_realtime.digest(token)
    if not pending or pending["body"] != body or pending.get("scope") != scope:
        pending = {"id":uuid.uuid4().hex,"body":body,"scope":scope}
        st.session_state["sound_pending_send"] = pending
    try:
        with st.spinner("요청 보내는 중…"):
            request_id=store.send(token,body,pending["id"])
        st.session_state.pop("sound_pending_send",None)
        st.session_state["sound_send_receipt"]={"token":token,"body":body,"id":request_id}
        invalidate_sound_views()
        # A user-initiated send refreshes both composer and inbox once, even
        # when Realtime is not configured. Never claim success before commit.
        st.rerun()
    except (AudioError,ValueError) as exc:
        pending["error"] = str(exc)
        st.session_state.pop("sound_send_receipt", None)
        flash_error(exc)
        if isinstance(exc, AudioError):
            st.rerun()  # Show the persisted retry card immediately, including after an uncertain commit.


def desk_action(store,room_id,request,action,message=""):
    if not engineer_access():
        st.error("음향석 접근번호를 다시 확인해 주세요.")
        return
    try:
        store.engineer_update(room_id,request["id"],request["revision"],st.session_state["sound_engineer_id"],st.session_state["sound_engineer_name"],action,message)
        st.rerun(scope="fragment")
    except (AudioError,ValueError) as exc:
        flash_error(exc)


def desk_live(store,room_id,snapshot=None,checked_at=None):
    if not engineer_access():
        st.warning("음향석 접속 시간이 끝났어요. 접근번호를 다시 입력해 주세요.")
        return
    try:
        room,threads=snapshot if snapshot is not None else store.conversations(room_id)
    except AudioError as exc:
        st.error("연결 확인 중 · 요청 수신이 지연될 수 있어요.")
        flash_error(exc)
        return
    closed=bool(room["closed"] or room["expires_at"]<=time.time())
    desk_alerts(room,threads)
    st.caption(f"{'예배방 종료 · 기록 열람' if closed else '대화 기록'} · 마지막 데이터 확인 {timestamp(checked_at or time.time())}")
    archived=sum(bool(t["person"].get("desk_archived")) for t in threads)
    st.subheader(f"진행 대화 {len(threads)-archived}명 · 보관 {archived}명")
    view=st.radio("대화 목록",["진행 대화","보관함"],horizontal=True,key="sound_thread_view")
    shown=[t for t in threads if bool(t["person"].get("desk_archived"))==(view=="보관함")]
    if not shown: st.info("보관한 대화가 없어요." if view=="보관함" else "진행 중인 대화가 없어요. 보관한 대화는 보관함에서 불러올 수 있어요.")
    if shown:
        # Unanswered conversations first; selection stays stable during live updates.
        shown.sort(key=lambda t:(not bool(t['waiting'] or t.get('new_message')), -t['last_activity']))
        by_person = {t['person']['id']:t for t in shown}
        selection_key = 'sound_selected_'+room_id+'_'+view
        if st.session_state.get(selection_key) not in by_person:
            st.session_state[selection_key] = next(iter(by_person))
        def description(pid):
            thread=by_person[pid]
            status='새 메시지' if thread.get('new_message') else f"처리 대기 {thread['waiting']}건" if thread['waiting'] else '확인한 대화'
            return f"{request_sender(thread['person'])} · {status}"
        selected=st.selectbox('대화 선택 · 미처리 우선',list(by_person),format_func=description,key=selection_key)
        thread=by_person[selected]
        chat_thread(room,thread,desk=True,act=lambda action,message="": thread_action(store,room,thread,action,message))


@st.cache_resource(show_spinner=False)
def prepare_realtime(database_url, _store, schema_version):
    audio_realtime.install(_store)
    return True


@st.fragment(run_every=3)
def live_panel(renderer, store, identity):
    """Push-first inbox. Timer probes metadata, never resets the composer."""
    is_desk = renderer is desk_live
    scope = audio_realtime.digest(("desk:" if is_desk else "person:") + identity)
    state = st.session_state.setdefault("sound_sync_"+scope, {})
    if is_desk and not engineer_access():
        state.clear()
        st.warning("음향석 접근번호를 다시 입력해 주세요.")
        return
    now = time.time()
    with st.expander('연결·새로고침'):
        force = refresh_requests_button("sound_desk_refresh" if is_desk else "sound_mine_refresh")
        reconnect=st.button("실시간 수신 다시 연결",type="tertiary",key="sound_reconnect")
    force = state.pop("force", False) or force
    url, key = secret("AUDIO_SUPABASE_URL"), secret("AUDIO_SUPABASE_PUBLISHABLE_KEY")
    ready = False
    if url and key and _realtime_component and now >= state.get("setup_retry", 0):
        try:
            url = audio_realtime.validate_settings(url,key)
            prepare_realtime(secret("AUDIO_DATABASE_URL"),store,"r37")
            ready = True
            state.pop("setup_error", None)
        except AudioError as exc:
            state.update(setup_error=str(exc), setup_retry=now+30)
    if reconnect:
        st.session_state["sound_rt_restart"] = uuid.uuid4().hex
        st.session_state.pop("sound_rt_auth",None)
        state.update(setup_retry=0, stopped=False, transport="auth")
        force = True
    cached = st.session_state.get("sound_rt_auth",{})
    valid = cached.get("scope")==scope and cached.get("expires",0)>now
    if _realtime_component:
        event = _realtime_component(url=url if ready else "",api_key=key if ready else "",scope=scope,
                enabled=not state.get("stopped",False),
                restart=st.session_state.get("sound_rt_restart",""),
                accepted_token=cached.get("token","") if valid else "",
                topic=cached.get("topic","") if valid else "",
                expires=cached.get("expires",0) if valid else 0,
                key="sound_realtime_events",default=None)
        if accept_event(state, event, scope, now) and ready and event.get("status")=="auth":
            try:
                token=event.get("token","")
                uid,expires = audio_realtime.verify_browser(url,key,token)
                topic,expires = audio_realtime.authorize(store,uid,expires,
                    participant_token=None if is_desk else identity,
                    room_id=identity if is_desk else None,
                    engineer_until=st.session_state.get("sound_engineer_until",0) if is_desk else 0)
                st.session_state["sound_rt_auth"]={"scope":scope,"token":token,"topic":topic,"expires":expires}
                state.pop("auth_error",None)
            except AudioError as exc:
                state["auth_error"] = str(exc)
    snapshot = read_snapshot(store, state, identity=identity, desk=is_desk,
                             engineer_until=st.session_state.get("sound_engineer_until",0), now=now, force=force)
    if state.get("error"):
        st.error("연결 끊김 · 마지막 기록일 수 있어요. 자동으로 다시 확인합니다." if not state.get("stopped") else "자동 수신 중단")
        st.caption(state["error"])
    elif state.get("stopped"):
        st.info("예배방 종료 · 자동 수신을 멈췄어요. 기록은 계속 볼 수 있습니다.")
    elif transport_healthy(state, now):
        st.caption("실시간 수신 정상 · 새 요청·답변을 자동 반영합니다.")
    elif state.get("transport")=="paused":
        st.caption("화면 복귀 시 놓친 대화를 확인합니다.")
    else:
        st.info("자동 확인으로 연결 중 · 약 3초마다 변경을 확인합니다. 새로고침하지 않아도 됩니다.")
    if not ready and not state.get("stopped"):
        st.caption(state.get("setup_error") or "실시간 설정이 없거나 연결 준비 중입니다. 자동 확인은 계속 작동합니다.")
    if state.get("auth_error") and not state.get("stopped"):
        st.caption(state["auth_error"])
    with st.container(key="sound_live_region"):
        if snapshot is not None:
            renderer(store,identity,snapshot=snapshot,checked_at=state.get("checked_at"))


def sound_entry_picker(identity):
    """Remember the surface, never use it as authentication or room membership."""
    if not st.session_state.get('sound_entry_choice_loaded') and isinstance(identity,dict):
        st.session_state['sound_entry_choice_loaded']=True
        if not st.session_state.get('sound_entry') and identity.get('entry') in {'kids','team','desk'}:
            st.session_state['sound_entry']=identity['entry']
    entry=st.session_state.get('sound_entry')
    if entry in {'kids','team','desk','resume'}:
        name={'kids':'키즈룸','team':'싱어·연주자','desk':'음향석','resume':'내 대화'}[entry]
        with st.expander(name+' · 사용 화면 변경'):
            st.caption('화면을 바꿔도 기존 대화는 삭제되지 않습니다. 음향석은 별도 인증이 필요합니다.')
            if st.button('다른 사용 화면 선택',key='sound_change_entry',width='stretch'):
                st.session_state['sound_entry']='choose'
                st.rerun()
        return entry
    st.caption('예배에 집중할 수 있도록, 필요한 소리를 편하게 요청하세요.')
    with st.container(key='sound_entry_cards'):
        columns=st.columns(2)
        for column,value,label,description in [
            (columns[0],'team','싱어·연주자','내 목소리와 악기, 모니터 음량을 요청해요.'),
            (columns[1],'kids','키즈룸','예배 소리를 조절하고 음향석과 대화해요.')]:
            with column:
                with st.container(border=True,key='sound_card_'+value):
                    st.caption('찬양팀' if value=='team' else '예배 공간')
                    if st.button(label,key='sound_entry_'+value,width='stretch'):
                        st.session_state['sound_entry']=value
                        st.session_state['sound_join_location']='키즈룸' if value=='kids' else '싱어'
                        st.rerun()
                    st.write(description)
        with st.container(key='sound_staff_entry'):
            st.caption('음향 담당자이신가요?')
            if st.button('음향석으로 들어가기 →',key='sound_entry_desk',type='tertiary'):
                st.session_state['sound_entry']='desk'
                st.rerun()
    st.caption('찬양·본문·예배 순서는 큐시트에서 확인하세요.')
    return None


def audio_page():
    # Limit Streamlit's stale-element fade override to this live inbox only.
    # Connection failures remain explicit, with the last successful check time.
    st.html('''<style>
    .st-key-sound_live_region [data-stale="true"] {
        opacity: 1 !important; transition: none !important;
    }
    [data-testid="stMainBlockContainer"] :is(.st-key-sound_mine_refresh_bar, .st-key-sound_desk_refresh_bar) div[data-testid="stButton"] button {
        min-height:56px !important; width:100% !important;
        background:#FFF1E3 !important; border:1px solid #E8B68C !important;
        border-radius:14px !important; color:#8F3C00 !important;
        -webkit-text-fill-color:#8F3C00 !important;
    }
    [data-testid="stMainBlockContainer"] :is(.st-key-sound_mine_refresh_bar, .st-key-sound_desk_refresh_bar) div[data-testid="stButton"] button * {
        color:#8F3C00 !important; -webkit-text-fill-color:#8F3C00 !important;
        font-size:16px !important; font-weight:750 !important;
    }
    [data-testid="stMainBlockContainer"] :is(.st-key-sound_mine_refresh_bar, .st-key-sound_desk_refresh_bar) div[data-testid="stButton"] button:hover {
        background:#FFE4C9 !important;
    }
    </style>''')
    st.title("음향 요청")
    st.html('''<style>
    .st-key-sound_entry_cards {max-width:760px;margin-top:12px}
    .st-key-sound_card_team,.st-key-sound_card_kids {background:white;border:1px solid #e7e4df!important;border-radius:22px!important;padding:24px!important;box-shadow:0 4px 18px #34271904}
    .st-key-sound_card_team {border-top:3px solid #d5a06c!important}
    .st-key-sound_card_kids {border-top:3px solid #94aaa0!important}
    .st-key-sound_entry_cards button {min-height:52px!important;text-align:left!important;justify-content:flex-start!important;background:#faf8f5!important;border:0!important;border-radius:12px!important;box-shadow:none!important;color:#25313c!important}
    .st-key-sound_entry_cards button p {font-size:20px!important;font-weight:700!important;color:inherit!important;-webkit-text-fill-color:inherit!important}
    .st-key-sound_entry_cards [data-testid="stMarkdownContainer"] p {font-size:15px;line-height:1.65;color:#66717b}
    .st-key-sound_entry_cards button:hover {background:#fff0df!important}
    .st-key-sound_staff_entry {margin-top:12px;padding:16px 4px!important;border-top:1px solid #e7e4df}
    .st-key-sound_staff_entry button {background:transparent!important;min-height:44px!important}
    .st-key-sound_staff_entry button p {font-size:15px!important;font-weight:600!important}
    @media(max-width:600px) {
      .st-key-sound_entry_cards [data-testid="stHorizontalBlock"] {flex-wrap:wrap!important}
      .st-key-sound_entry_cards [data-testid="stColumn"] {min-width:100%!important;flex:1 1 100%!important}
      .st-key-sound_card_team,.st-key-sound_card_kids {padding:18px!important}
    }
    </style>''')
    token=st.session_state.get('sound_person_token')
    identity = _identity_component(token_to_save=token or '', entry_to_save=st.session_state.get('sound_entry',''),
        clear_epoch=st.session_state.get('sound_clear_epoch',''),key='sound_browser_identity',default=None) if _identity_component else None
    if not st.session_state.get('sound_entry') and (token or (isinstance(identity,dict) and identity.get('token'))):
        st.session_state['sound_entry']='resume'
    entry=sound_entry_picker(identity)
    if not entry:
        return
    url=secret("AUDIO_DATABASE_URL")
    if not url:
        st.info("음향 요청 기능을 준비 중이에요. 관리자가 전용 저장소를 연결하면 사용할 수 있어요.")
        return
    try:
        store=store_for(url)
    except AudioError as exc:
        flash_error(exc)
        st.caption(f"실행 버전: {APP_VERSION} · 음향 저장소 초기 연결 실패")
        st.info('오류 코드와 괄호 안 단계·진단을 함께 알려주세요. 비밀번호나 Secrets는 보내지 마세요. 파일을 업데이트했다면 전체 파일 업로드와 Streamlit Reboot 여부도 확인해 주세요.')
        return
    if entry!='desk':
        token=st.session_state.get("sound_person_token")
        if not token and isinstance(identity, dict) and identity.get("token") and not st.session_state.get("sound_skip_recovery"):
            saved = str(identity["token"])
            if 32 <= len(saved) <= 128:
                try:
                    store.mine(saved)
                    st.session_state["sound_person_token"] = saved
                    st.rerun()
                except AudioError:
                    st.caption("자동 복귀하지 못했어요. 예배방에 입장하거나 개인 복귀코드를 확인해 주세요.")
        if not token:
            st.button("예배방 목록 새로고침",key="sound_rooms_refresh",type="tertiary")
            try:
                available = store.active_rooms()
            except AudioError as exc:
                flash_error(exc)
                available = []
            room_labels = {r["id"]:r["label"] for r in available}
            if not available:
                st.info("지금 열린 예배방이 없어요. 음향석에서 방을 만든 뒤 목록을 새로고침해 주세요.")
            if entry=='kids':
                location='키즈룸'
                st.caption('키즈룸으로 참여합니다. 예배방을 확인한 뒤 입장해 주세요.')
            else:
                if st.session_state.get('sound_join_location') not in {'싱어','세션'}:
                    st.session_state['sound_join_location']='싱어'
                location = st.radio("내 구분",['싱어','세션'],format_func=lambda v:'연주자' if v=='세션' else v,horizontal=True,key="sound_join_location")
            preset,custom = instrument_picker("sound_join") if location=="세션" else ("","")
            with st.form("sound_join"):
                selected_room=st.selectbox("참여할 예배방",list(room_labels),format_func=room_labels.get,placeholder="예배방을 선택하세요",disabled=not available)
                alias=st.text_input("내 별명",placeholder={"키즈룸":"비워두면 키즈룸으로 표시해요", "세션":"선택 사항 · 비워두면 악기 이름으로 표시해요", "싱어":"예: 1번 마이크, 인도자"}[location],max_chars=30)
                if location=="세션":
                    st.caption("같은 악기로 여러 명이 접속하면 서로 다른 별명을 적어 주세요.")
                if st.form_submit_button("입장",type="primary",width="stretch",disabled=not available):
                    token=st.session_state.setdefault("sound_join_token",secrets.token_urlsafe(32))
                    try:
                        instrument=selected_instrument(location,preset,custom)
                        name=alias.strip() or ("키즈룸" if location=="키즈룸" else instrument)
                        store.join_room(selected_room,name,token,location=location,instrument=instrument)
                        st.session_state["sound_person_token"]=token
                        st.session_state.pop("sound_skip_recovery",None)
                        st.session_state.pop("sound_join_token",None)
                        st.rerun()
                    except (AudioError,ValueError) as exc:
                        flash_error(exc)
            with st.expander("새로고침했나요? 내 요청으로 돌아가기"):
                with st.form("sound_recover"):
                    recovery=st.text_input("개인 복귀코드",type="password")
                    if st.form_submit_button("돌아가기"):
                        try:
                            store.mine(recovery.strip())
                            st.session_state["sound_person_token"]=recovery.strip()
                            st.session_state.pop("sound_skip_recovery",None)
                            st.rerun()
                        except AudioError as exc:
                            flash_error(exc)
            return
        with st.expander("내 정보·복귀코드"):
            st.caption("같은 브라우저에서는 자동 복귀해요. 브라우저가 저장을 차단하거나 다른 기기라면 이 코드로 돌아올 수 있어요. 공유하지 마세요.")
            st.code(token,language=None)
            try:
                current=store.mine(token)[0]
            except AudioError as exc:
                flash_error(exc)
                current=None
            if current:
                groups=list(GROUPS) if current["location"] in GROUPS else ["예배팀",*GROUPS]
                location=st.selectbox("내 구분 변경",groups,index=groups.index(current["location"]),key="sound_edit_group")
                preset,custom=instrument_picker("sound_edit",current.get("instrument","")) if location=="세션" else ("","")
                with st.form("sound_rename"):
                    alias=st.text_input("내 별명 변경",value=current["alias"],max_chars=30)
                    if st.form_submit_button("내 정보 저장"):
                        try:
                            instrument=selected_instrument(location,preset,custom)
                            name=alias.strip() or ("키즈룸" if location=="키즈룸" else instrument)
                            if location=="세션" and current["alias"]==current.get("instrument") and name==current["alias"]:
                                name=instrument
                            store.rename(token,name,location=location,instrument=instrument)
                            st.session_state.pop("sound_pending_send",None)
                            st.rerun()
                        except (AudioError,ValueError) as exc:
                            flash_error(exc)
            if st.button("나가기 · 다른 예배방 선택",key="sound_leave"):
                st.session_state.pop("sound_person_token",None)
                st.session_state.pop("sound_pending_send",None)
                st.session_state["sound_clear_epoch"] = uuid.uuid4().hex
                st.session_state["sound_skip_recovery"] = True
                st.rerun()
        # A QR role hint must not silently replace an existing private identity.
        try:
            current_person=store.mine(token)[0]
            if entry=='resume':
                st.session_state['sound_entry']='kids' if current_person.get('location')=='키즈룸' else 'team'
            elif (entry=='kids') != (current_person.get('location')=='키즈룸'):
                st.info('저장된 기존 대화로 돌아왔어요. 구분을 바꾸려면 위 내 정보·복귀코드에서 변경하거나 다른 예배방을 선택하세요.')
        except AudioError:
            pass
        participant_controls(store,token)
        live_panel(participant_live,store,token)
        return
    if not engineer_access():
        pin=secret("AUDIO_ENGINEER_PIN")
        if not pin:
            st.info("관리자가 음향석 접근번호를 설정하면 수신 화면을 사용할 수 있어요.")
            return
        locked=st.session_state.get("sound_lock_until",0)>time.time()
        with st.form("sound_login"):
            name=st.text_input("엔지니어 이름",max_chars=30)
            entered=st.text_input("음향석 접근번호",type="password")
            if st.form_submit_button("음향석 입장",disabled=locked):
                if hmac.compare_digest(entered,pin) and name.strip():
                    st.session_state.update(sound_engineer_until=time.time()+12*3600,sound_engineer_name=name.strip(),sound_engineer_id=uuid.uuid4().hex,sound_failures=0)
                    st.rerun()
                else:
                    failures=st.session_state.get("sound_failures",0)+1
                    st.session_state["sound_failures"]=failures
                    if failures>=5:
                        st.session_state["sound_lock_until"]=time.time()+600
                        st.session_state["sound_failures"]=0
                    st.error("이름과 접근번호를 확인해 주세요.")
        if locked:
            st.caption("입력 확인을 잠시 멈췄어요. 10분 뒤 다시 시도해 주세요.")
        return
    st.caption(f"음향석 · {st.session_state['sound_engineer_name']} · 접속 후 12시간 유지")
    entry_links_panel()
    if st.button("음향석 로그아웃"):
        st.session_state["sound_engineer_until"]=0
        stop_cross_page_monitor()
        st.rerun()
    try:
        rooms=store.rooms_for_desk()
    except AudioError as exc:
        flash_error(exc)
        return
    with st.expander("예배방 만들기",expanded=not rooms):
        with st.form("sound_room_create"):
            label=st.text_input("예배방 이름",value=datetime.now(ZoneInfo("Asia/Seoul")).strftime("%m/%d 예배"),max_chars=80)
            if st.form_submit_button("만들기"):
                pending=st.session_state.setdefault("sound_new_room",{"id":uuid.uuid4().hex,"code":secrets.token_urlsafe(9)})
                try:
                    store.create_room(label,pending["code"],pending["id"])
                    st.session_state.pop("sound_new_room",None)
                    st.rerun()
                except (AudioError,ValueError) as exc:
                    flash_error(exc)
    st.caption("참여자는 방 이름을 선택해 입장해요. 생성 후 12시간 동안 열려요. 방 삭제는 음향석에서만 할 수 있어요.")
    if st.session_state.pop("sound_room_deleted",False):
        st.success("예배방과 해당 방의 요청·답변을 삭제했어요.")
    if not rooms:
        return
    room_map={r["id"]:r["label"]+(" · 종료됨" if r["closed"] or r["expires_at"]<=time.time() else "") for r in rooms}
    room_ids = list(room_map)
    previous_room = st.session_state.get("sound_monitor_room")
    room_id=st.selectbox("수신할 예배방",room_ids,format_func=room_map.get,
                        index=room_ids.index(previous_room) if previous_room in room_ids else 0,
                        key="sound_desk_room_select")
    st.session_state["sound_monitor_room"] = room_id
    selected_room = next(room for room in rooms if room["id"] == room_id)
    if selected_room["closed"] or selected_room["expires_at"] <= time.time():
        stop_cross_page_monitor()
    else:
        with st.expander("예배방 종료"):
            st.caption("새 요청을 마감하고 진행 중인 요청을 종료합니다. 이전 대화는 계속 볼 수 있어요.")
            if st.button("이 방의 음향 요청 마감", key="sound_close_"+room_id):
                try:
                    store.close_room(room_id)
                    stop_cross_page_monitor()
                    invalidate_sound_views()
                    st.rerun()
                except AudioError as exc:
                    flash_error(exc)
        st.session_state["sound_monitor_enabled"] = st.toggle(
            "다른 메뉴에서도 무음 알림 받기", value=st.session_state.get("sound_monitor_enabled", False),
            key="sound_monitor_choice", help="음향석 로그인과 선택한 방이 유효한 동안 5초마다 확인합니다. 브라우저 종료·절전 중 알림은 보장하지 않습니다.")
    with st.expander("예배방 삭제"):
        st.text(f"삭제할 방: {room_map[room_id]}")
        st.warning("이 방의 참여 정보·요청·답변·보관된 대화를 모두 삭제해요. 복구할 수 없으며, 접속 중인 참여자도 더 이상 요청할 수 없어요.")
        confirmed=st.checkbox("이 방의 모든 기록을 영구 삭제하는 데 동의해요",key=f"sound_delete_confirm_{room_id}")
        if st.button("이 예배방 삭제",disabled=not confirmed,key=f"sound_delete_{room_id}",width="stretch"):
            try:
                delete_room_as_desk(store,room_id)
                st.session_state.pop("sound_room_invite",None)
                st.session_state["sound_room_deleted"]=True
                st.rerun()
            except AudioError as exc:
                flash_error(exc)
    live_panel(desk_live,store,room_id)
