"""
BCB Supply Chain Graph Explorer — Streamlit web app for Relationship Managers.

Pages:
  1. Client Explorer   — search a business, see counterparties + TCS breakdown
  2. Network Map       — interactive visual graph of a business's payment network
  3. Risk Flags        — pre-run AML/risk signals (circular flows, concentration, velocity)
  4. Industry Flow     — heatmap of payment volumes between industries

Run:
  streamlit run app/streamlit_app.py
"""

import os
import tempfile

import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import streamlit as st
import streamlit.components.v1 as components
import yaml
from neo4j import GraphDatabase
from pyvis.network import Network

# ---------------------------------------------------------------------------
# Config + Neo4j connection
# ---------------------------------------------------------------------------

CONFIG_PATH = os.path.join(os.path.dirname(__file__), "..", "config.yml")

with open(CONFIG_PATH) as f:
    CFG = yaml.safe_load(f)

NEO4J = CFG["neo4j"]


@st.cache_resource
def get_driver():
    return GraphDatabase.driver(
        NEO4J["uri"],
        auth=(NEO4J["user"], NEO4J["password"]),
    )


def query(cypher: str, **params) -> list[dict]:
    driver = get_driver()
    with driver.session() as session:
        result = session.run(cypher, **params)
        return [dict(r) for r in result]


# ---------------------------------------------------------------------------
# Page config
# ---------------------------------------------------------------------------

st.set_page_config(
    page_title="Supply Chain Graph Explorer",
    page_icon="🔗",
    layout="wide",
)

PAGES = ["Client Explorer", "Network Map", "Risk Flags", "Industry Flow"]
page = st.sidebar.radio("Navigation", PAGES)
st.sidebar.markdown("---")
st.sidebar.caption("BCB Graph POC · Neo4j + Splink")


# ---------------------------------------------------------------------------
# Helper: business search autocomplete
# ---------------------------------------------------------------------------

@st.cache_data(ttl=60)
def all_business_names() -> list[str]:
    rows = query("MATCH (b:Business) RETURN b.name AS name ORDER BY name")
    return [r["name"] for r in rows]


def business_selector(label: str = "Select business", key: str = "biz") -> str:
    names = all_business_names()
    return st.selectbox(label, names, key=key)


# ===========================================================================
# PAGE 1 — Client Explorer
# ===========================================================================

if page == "Client Explorer":
    st.title("Client Explorer")
    st.caption("Search a business to see their counterparties and payment breakdown.")

    col1, col2 = st.columns([2, 1])
    with col1:
        selected = business_selector("Business", key="explorer_biz")
    with col2:
        limit = st.slider("Top N counterparties", 5, 30, 10, key="explorer_limit")

    if selected:
        # --- Business info card ---
        info = query(
            "MATCH (b:Business {name: $name}) RETURN b", name=selected
        )
        if info:
            b = info[0]["b"]
            c1, c2, c3, c4 = st.columns(4)
            c1.metric("Industry", b.get("industry", "—"))
            c2.metric("Country", b.get("country", "—"))
            c3.metric("City", b.get("city", "—"))
            c4.metric("Reg. No.", b.get("registration_number", "—"))

        st.divider()

        col_left, col_right = st.columns(2)

        # --- Top counterparties ---
        with col_left:
            st.subheader("Top Counterparties")
            rows = query(
                """
                MATCH (b:Business {name: $name})-[:HAS_ACCOUNT]->(a:Account)
                MATCH (a)-[t:TRANSACTED_WITH]->(a2:Account)<-[:HAS_ACCOUNT]-(cp:Business)
                WHERE t.status = 'SETTLED'
                RETURN cp.name AS counterparty,
                       cp.industry AS industry,
                       count(t) AS transactions,
                       round(sum(t.amount), 2) AS volume
                ORDER BY volume DESC
                LIMIT $limit
                """,
                name=selected,
                limit=limit,
            )
            if rows:
                df = pd.DataFrame(rows)
                df["volume"] = df["volume"].apply(lambda x: f"${x:,.0f}")
                st.dataframe(df, use_container_width=True, hide_index=True)
            else:
                st.info("No outbound settled transactions found.")

        # --- TCS category breakdown ---
        with col_right:
            st.subheader("Payment Category Breakdown")
            cat_rows = query(
                """
                MATCH (b:Business {name: $name})-[:HAS_ACCOUNT]->(a:Account)
                MATCH (a)-[t:TRANSACTED_WITH]->(:Account)
                WHERE t.status = 'SETTLED'
                RETURN t.tcs_l1 AS category,
                       t.tcs_l2 AS subcategory,
                       count(t) AS txns,
                       round(sum(t.amount), 2) AS volume
                ORDER BY volume DESC
                """,
                name=selected,
            )
            if cat_rows:
                df_cat = pd.DataFrame(cat_rows)
                fig = px.bar(
                    df_cat,
                    x="volume",
                    y="subcategory",
                    color="category",
                    orientation="h",
                    labels={"volume": "Total Volume ($)", "subcategory": ""},
                    height=350,
                )
                fig.update_layout(margin=dict(l=0, r=0, t=20, b=0), legend_title="L1 Category")
                st.plotly_chart(fig, use_container_width=True)

        # --- Inbound vs outbound summary ---
        st.divider()
        st.subheader("Transaction Summary")
        summary = query(
            """
            MATCH (b:Business {name: $name})-[:HAS_ACCOUNT]->(a:Account)
            OPTIONAL MATCH (a)-[out:TRANSACTED_WITH]->(:Account)
                WHERE out.status = 'SETTLED'
            OPTIONAL MATCH (:Account)-[inc:TRANSACTED_WITH]->(a)
                WHERE inc.status = 'SETTLED'
            RETURN
                count(DISTINCT out) AS outbound_count,
                round(sum(out.amount), 2) AS outbound_volume,
                count(DISTINCT inc) AS inbound_count,
                round(sum(inc.amount), 2) AS inbound_volume
            """,
            name=selected,
        )
        if summary:
            s = summary[0]
            s1, s2, s3, s4 = st.columns(4)
            s1.metric("Outbound Txns", f"{s['outbound_count']:,}")
            s2.metric("Outbound Volume", f"${s['outbound_volume'] or 0:,.0f}")
            s3.metric("Inbound Txns", f"{s['inbound_count']:,}")
            s4.metric("Inbound Volume", f"${s['inbound_volume'] or 0:,.0f}")


# ===========================================================================
# PAGE 2 — Network Map
# ===========================================================================

elif page == "Network Map":
    st.title("Network Map")
    st.caption("Visual graph of a business's payment network. Node size = transaction volume.")

    col1, col2 = st.columns([2, 1])
    with col1:
        selected = business_selector("Business", key="network_biz")
    with col2:
        hops = st.selectbox("Network depth", [1, 2], index=0, key="network_hops")

    if selected:
        with st.spinner("Building network graph..."):
            if hops == 1:
                rows = query(
                    """
                    MATCH (b:Business {name: $name})-[:HAS_ACCOUNT]->(:Account)
                        -[t:TRANSACTED_WITH]->(:Account)<-[:HAS_ACCOUNT]-(cp:Business)
                    WHERE t.status = 'SETTLED'
                    WITH b, cp,
                         count(t) AS txns,
                         round(sum(t.amount), 2) AS volume,
                         collect(DISTINCT t.tcs_l1)[0] AS main_cat
                    RETURN b.name AS src, b.industry AS src_ind,
                           cp.name AS dst, cp.industry AS dst_ind,
                           txns, volume, main_cat
                    ORDER BY volume DESC LIMIT 80
                    """,
                    name=selected,
                )
            else:
                rows = query(
                    """
                    MATCH (b:Business {name: $name})-[:HAS_ACCOUNT]->(:Account)
                        -[:TRANSACTED_WITH]->(:Account)<-[:HAS_ACCOUNT]-(hop1:Business)
                        -[:HAS_ACCOUNT]->(:Account)-[t2:TRANSACTED_WITH]->(:Account)
                        <-[:HAS_ACCOUNT]-(hop2:Business)
                    WHERE t2.status = 'SETTLED' AND hop2 <> b
                    WITH b, hop1, hop2,
                         count(t2) AS txns,
                         round(sum(t2.amount), 2) AS volume
                    RETURN b.name AS src, b.industry AS src_ind,
                           hop1.name AS mid, hop1.industry AS mid_ind,
                           hop2.name AS dst, hop2.industry AS dst_ind,
                           txns, volume
                    ORDER BY volume DESC LIMIT 60
                    """,
                    name=selected,
                )

        # --- Build pyvis graph ---
        INDUSTRY_COLORS = {
            "RETAIL": "#4e79a7", "MANUFACTURING": "#f28e2b", "LOGISTICS": "#e15759",
            "TECHNOLOGY": "#76b7b2", "CONSTRUCTION": "#59a14f", "HOSPITALITY": "#edc948",
            "HEALTHCARE": "#b07aa1", "FINANCE": "#ff9da7", "AGRICULTURE": "#9c755f",
            "ENERGY": "#bab0ac",
        }

        net = Network(height="600px", width="100%", bgcolor="#0e1117", font_color="white")
        net.set_options("""
        {
          "physics": {"stabilization": {"iterations": 100}},
          "edges": {"smooth": {"type": "curvedCW", "roundness": 0.2}},
          "interaction": {"hover": true}
        }
        """)

        added_nodes: set[str] = set()

        def add_node(name: str, industry: str, is_focus: bool = False):
            if name not in added_nodes:
                color = "#ff4b4b" if is_focus else INDUSTRY_COLORS.get(industry, "#aaaaaa")
                size = 30 if is_focus else 15
                net.add_node(name, label=name, title=f"{name}\n{industry}",
                             color=color, size=size)
                added_nodes.add(name)

        if rows and hops == 1:
            for r in rows:
                add_node(r["src"], r["src_ind"], is_focus=True)
                add_node(r["dst"], r["dst_ind"])
                width = max(1, min(10, r["volume"] / 50_000))
                net.add_edge(r["src"], r["dst"],
                             title=f"${r['volume']:,.0f} · {r['txns']} txns · {r['main_cat']}",
                             width=width, color="#888888")
        elif rows and hops == 2:
            for r in rows:
                add_node(r["src"], r["src_ind"], is_focus=True)
                add_node(r["mid"], r["mid_ind"])
                add_node(r["dst"], r["dst_ind"])
                if not any(e["from"] == r["src"] and e["to"] == r["mid"]
                           for e in net.get_edges()):
                    net.add_edge(r["src"], r["mid"], color="#888888")
                width = max(1, min(8, r["volume"] / 50_000))
                net.add_edge(r["mid"], r["dst"],
                             title=f"${r['volume']:,.0f} · {r['txns']} txns",
                             width=width, color="#666666")

        with tempfile.NamedTemporaryFile(suffix=".html", delete=False, mode="w") as f:
            net.save_graph(f.name)
            html = open(f.name).read()

        components.html(html, height=620, scrolling=False)

        # Legend
        st.caption("Red node = selected business · Edge width = volume · Hover for details")
        legend_cols = st.columns(5)
        for i, (ind, col) in enumerate(list(INDUSTRY_COLORS.items())[:10]):
            legend_cols[i % 5].markdown(
                f'<span style="color:{col}">■</span> {ind}', unsafe_allow_html=True
            )


# ===========================================================================
# PAGE 3 — Risk Flags
# ===========================================================================

elif page == "Risk Flags":
    st.title("Risk Flags")
    st.caption("Pre-computed risk signals across the full portfolio.")

    tab1, tab2, tab3 = st.tabs(["Circular Flows", "High Velocity", "Multi-Bank"])

    # --- Circular flows ---
    with tab1:
        st.subheader("Circular Payment Flows (Round-Tripping)")
        st.caption("Businesses forming A→B→C→A payment loops — potential structuring signal.")
        with st.spinner("Scanning for circular flows..."):
            rows = query(
                """
                MATCH (b1:Business)-[:HAS_ACCOUNT]->(:Account)-[:TRANSACTED_WITH]->(:Account)
                    <-[:HAS_ACCOUNT]-(b2:Business)-[:HAS_ACCOUNT]->(:Account)
                    -[:TRANSACTED_WITH]->(:Account)<-[:HAS_ACCOUNT]-(b3:Business)
                    -[:HAS_ACCOUNT]->(:Account)-[:TRANSACTED_WITH]->(:Account)
                    <-[:HAS_ACCOUNT]-(b1)
                WHERE b1 <> b2 AND b2 <> b3 AND b1 <> b3
                  AND id(b1) < id(b2)
                RETURN b1.name AS business_a,
                       b2.name AS business_b,
                       b3.name AS business_c
                LIMIT 50
                """
            )
        if rows:
            st.error(f"⚠ {len(rows)} circular flow pattern(s) detected")
            st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)
        else:
            st.success("No circular flows detected.")

    # --- High velocity ---
    with tab2:
        st.subheader("High-Velocity Accounts")
        st.caption("Accounts with unusually high transaction counts — potential structuring.")

        col1, col2 = st.columns(2)
        start = col1.date_input("From", value=pd.Timestamp("2022-01-01"))
        end = col2.date_input("To", value=pd.Timestamp("2024-12-31"))

        with st.spinner("Scanning accounts..."):
            rows = query(
                """
                MATCH (a:Account)-[t:TRANSACTED_WITH]->(:Account)
                WHERE t.date >= $start AND t.date <= $end
                  AND t.status = 'SETTLED'
                WITH a, count(t) AS txn_count, round(sum(t.amount), 2) AS volume
                WHERE txn_count > 20
                MATCH (b:Business)-[:HAS_ACCOUNT]->(a)
                RETURN b.name AS business,
                       b.industry AS industry,
                       a.bank AS bank,
                       txn_count AS transactions,
                       volume AS total_volume
                ORDER BY txn_count DESC
                LIMIT 30
                """,
                start=str(start),
                end=str(end),
            )
        if rows:
            df = pd.DataFrame(rows)
            df["total_volume"] = df["total_volume"].apply(lambda x: f"${x:,.0f}")
            # colour-code by transaction count
            st.dataframe(
                df.style.background_gradient(subset=["transactions"], cmap="Reds"),
                use_container_width=True,
                hide_index=True,
            )
        else:
            st.info("No high-velocity accounts in this period.")

    # --- Multi-bank ---
    with tab3:
        st.subheader("Multi-Bank Businesses")
        st.caption("Businesses with accounts at 3+ banks — concentration/fragmentation signal.")
        with st.spinner("Scanning..."):
            rows = query(
                """
                MATCH (b:Business)-[:HAS_ACCOUNT]->(a:Account)
                WITH b, collect(DISTINCT a.bank) AS banks
                WHERE size(banks) >= 3
                RETURN b.name AS business,
                       b.industry AS industry,
                       b.country AS country,
                       banks,
                       size(banks) AS num_banks
                ORDER BY num_banks DESC
                """
            )
        if rows:
            df = pd.DataFrame(rows)
            df["banks"] = df["banks"].apply(lambda x: ", ".join(x))
            st.dataframe(df, use_container_width=True, hide_index=True)
        else:
            st.info("No businesses with 3+ banks found.")


# ===========================================================================
# PAGE 4 — Industry Flow
# ===========================================================================

elif page == "Industry Flow":
    st.title("Industry Flow Matrix")
    st.caption("Total settled payment volume between industry pairs.")

    with st.spinner("Loading matrix..."):
        rows = query(
            """
            MATCH (src:Business)-[:HAS_ACCOUNT]->(:Account)
                -[t:TRANSACTED_WITH]->(:Account)<-[:HAS_ACCOUNT]-(dst:Business)
            WHERE t.status = 'SETTLED' AND src.industry <> dst.industry
            RETURN src.industry AS from_industry,
                   dst.industry AS to_industry,
                   round(sum(t.amount), 2) AS volume
            ORDER BY volume DESC
            """
        )

    if rows:
        df = pd.DataFrame(rows)
        matrix = df.pivot(index="from_industry", columns="to_industry", values="volume").fillna(0)

        fig = px.imshow(
            matrix,
            color_continuous_scale="Blues",
            labels=dict(x="To Industry", y="From Industry", color="Volume ($)"),
            aspect="auto",
            height=520,
        )
        fig.update_layout(
            margin=dict(l=0, r=0, t=30, b=0),
            coloraxis_colorbar=dict(title="Volume ($)"),
        )
        st.plotly_chart(fig, use_container_width=True)

        st.divider()
        st.subheader("Top Industry Pairs")
        df_top = df.sort_values("volume", ascending=False).head(15).reset_index(drop=True)
        df_top["volume"] = df_top["volume"].apply(lambda x: f"${x:,.0f}")
        st.dataframe(df_top, use_container_width=True, hide_index=True)
