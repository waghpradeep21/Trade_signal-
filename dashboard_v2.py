"""Separate SMT Expert V2 research dashboard. Does not start or modify V1 live engine."""
import os
import pandas as pd
import streamlit as st
import analyze_v2 as A

# Make Streamlit secrets available to the Upstox client, matching V1 behaviour.
try:
    for _k, _v in st.secrets.items():
        if isinstance(_v, (str, int, float)):
            os.environ[_k] = str(_v)
except Exception:
    pass

st.set_page_config(page_title="SMT Expert V2 Research",layout="wide")
st.title("SMT Expert V2 — Research & Backtesting")
st.warning("Research only. V2 is isolated from V1 and does not place orders. Index backtests are not option-premium backtests.")
with st.sidebar:
    st.header("Experiment setup")
    feed=st.selectbox("Historical data",["upstox","csv"])
    months=st.selectbox("History (months)",[3,6,12,24,36],index=4)
    interval=st.selectbox("Entry timeframe",["5m"],index=0)
    symbols=st.multiselect("Markets",["nifty","banknifty","sensex"],default=["nifty","banknifty","sensex"])
    cost=st.number_input("Round-trip index cost proxy (bps)",min_value=0.0,max_value=100.0,value=3.0,step=.5)
    csv_text=st.text_area("CSV mapping (only for CSV feed)","nifty=nifty_5m.csv,banknifty=banknifty_5m.csv,sensex=sensex_5m.csv",height=80)
    run=st.button("Run all experiments",type="primary",disabled=not symbols)
st.caption("Modes: trend continuation, liquidity reversal, breakout. Each tested separately at 1R, 1.2R, 1.5R and 2R.")
if run:
    csvmap=dict(x.split("=",1) for x in csv_text.split(",") if "=" in x)
    frames={}
    with st.spinner("Loading historical candles and running chronological tests..."):
        for sym in symbols:
            try:
                frames[sym]=A.load_data(sym,feed,months,interval,csvmap)
                st.success(f"{sym.upper()}: loaded {len(frames[sym]):,} closed candles")
            except Exception as e: st.error(f"{sym.upper()}: {type(e).__name__}: {e}")
        if frames:
            cut,trades,report=A.run_all(frames,cost)
            st.subheader("Chronological out-of-sample report")
            st.code(report,language="text")
            if not trades.empty:
                st.subheader("Trade log")
                st.dataframe(trades,use_container_width=True)
                st.download_button("Download V2 trades CSV",trades.to_csv(index=False).encode(),"v2_experiment_trades.csv","text/csv")
            st.download_button("Download V2 report",report.encode(),"v2_experiment_report.txt","text/plain")
else:
    st.info("Choose your markets and click Run all experiments. V1 dashboard.py remains unchanged.")
