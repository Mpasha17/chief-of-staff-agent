"""Streamlit dashboard: approval queue, briefing, telemetry.  `streamlit run dashboard/app.py`"""

from __future__ import annotations

import streamlit as st

from cos_agent.service import ChiefOfStaff

st.set_page_config(page_title="Chief of Staff", page_icon="🗂️", layout="wide")


@st.cache_resource
def svc() -> ChiefOfStaff:
    return ChiefOfStaff()


cos = svc()
st.title("🗂️ AI Chief of Staff")
c1, c2, c3 = st.columns([1, 1, 3])
if c1.button("▶ Run triage cycle"):
    res = cos.run_once()
    st.toast(f"{res['events']} new items → {res['tasks']} tasks")
stats = cos.store.stats()
c2.metric("Awaiting approval", stats.get("awaiting_approval", 0))
c3.caption(f"LLM: `{cos.llm.describe()}` · queue: {stats}")

tab_q, tab_b, tab_all, tab_m = st.tabs(["Approval queue", "Briefing", "All tasks", "Telemetry"])
ICON = {"P0": "🔴", "P1": "🟠", "P2": "🟡", "P3": "⚪"}

with tab_q:
    items = cos.store.list("awaiting_approval")
    if not items:
        st.success("Queue is empty.")
    for t in items:
        e, d = t["event"], t["decision"]
        with st.expander(
            f"{ICON[t['priority']]} {t['priority']} · {e['source']} · {e['actor']['name']} — "
            f"{e.get('subject') or e['body'][:60]} → {t['action_type']}",
            expanded=t["priority"] in {"P0", "P1"},
        ):
            st.caption(d["action"]["rationale"])
            flags = [f for f in d.get("safety_flags", []) if not f.startswith("rule:")]
            if flags:
                st.warning("Safety: " + ", ".join(flags))
            with st.popover("Original message"):
                st.text(e["body"])
            draft = st.text_area("Draft", t.get("draft") or "", key=f"d-{t['id']}", height=160)
            a, b, c = st.columns(3)
            if a.button("✅ Approve & send", key=f"a-{t['id']}"):
                st.write(cos.approve(t["id"], draft if draft != (t.get("draft") or "") else None, actor="dashboard"))
                st.rerun()
            if b.button("💾 Save edit", key=f"e-{t['id']}"):
                cos.edit(t["id"], draft, actor="dashboard")
                st.rerun()
            if c.button("❌ Reject", key=f"r-{t['id']}"):
                cos.reject(t["id"], actor="dashboard")
                st.rerun()

with tab_b:
    st.markdown(cos.briefing())

with tab_all:
    rows = [
        {
            "id": t["id"],
            "state": t["state"],
            "priority": t["priority"],
            "category": t["category"],
            "action": t["action_type"],
            "from": t["event"]["actor"]["name"],
            "attempts": t["attempts"],
        }
        for t in cos.store.list()
    ]
    st.dataframe(rows, use_container_width=True)

with tab_m:
    m = cos.metrics()["telemetry"]
    k1, k2, k3, k4 = st.columns(4)
    k1.metric("LLM calls", m["llm_calls"])
    k2.metric("Tokens in/out", f"{m['total_input_tokens']}/{m['total_output_tokens']}")
    k3.metric("p95 LLM latency", f"{m['p95_llm_latency_ms']:.0f} ms")
    k4.metric("Cost (list price)", f"${m['total_cost_usd']:.4f}")
    st.json(m["by_step"])
