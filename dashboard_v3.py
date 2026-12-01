"""SMT Expert V3 research dashboard. Isolated from dashboard.py / V1 live engine."""
import os
import io
import pandas as pd
import streamlit as st
import plotly.express as px
import v3_lab as V
import options_lab as O
from upstox_options_downloader import UpstoxOptionsDownloader, UpstoxDownloadError, UpstoxPlusRequired

try:
    for _k,_v in st.secrets.items():
        if isinstance(_v,(str,int,float)): os.environ[_k]=str(_v)
except Exception: pass

st.set_page_config(page_title="SMT Expert V3 Lab",layout="wide")
st.title("SMT Expert V3 — Strategy Research Lab")
st.warning("Research-only. This lab does not place orders or change V1. Current experiments use underlying index OHLC; they are NOT actual CE/PE option-premium backtests.")
with st.sidebar:
    st.header("Backtest configuration")
    feed=st.selectbox("Historical data",["upstox","csv"])
    months=st.selectbox("History (months)",[3,6,12,24,36],index=2)
    interval=st.selectbox("Timeframe",["5m"],index=0)
    symbols=st.multiselect("Markets",["nifty","banknifty","sensex"],default=["nifty","banknifty","sensex"])
    rr=st.select_slider("Reward / risk",options=[1.0,1.2,1.5,2.0,2.5,3.0],value=2.0)
    sl=st.select_slider("Stop distance (ATR)",options=[0.8,1.0,1.2,1.5,1.8,2.0],value=1.5)
    cost=st.number_input("Round-trip index cost proxy (bps)",min_value=0.0,max_value=100.0,value=5.0,step=0.5)
    st.caption("Index proxy only: cost_R = (bps / 10,000 × index entry) / initial stop distance. Not option brokerage or premium spread.")
    max_day=st.number_input("Max trades per day",min_value=1,max_value=10,value=2)
    loss_stop=st.number_input("Stop after consecutive losses",min_value=1,max_value=5,value=2)
    csv_text=st.text_area("CSV mapping (CSV mode)","nifty=nifty_5m.csv,banknifty=banknifty_5m.csv,sensex=sensex_5m.csv",height=70)
    run=st.button("Run V3 experiments",type="primary",disabled=not symbols)

st.subheader("Independent experiments")
for code,(desc,key) in V.EXPERIMENTS.items(): st.write(f"**{code}** — {desc}")
st.caption("E06 regime switch is also included: trend pullback in directional regimes, mean reversion in quiet regimes, no trades in the middle regime.")
if run:
    csvmap=dict(x.strip().split("=",1) for x in csv_text.split(",") if "=" in x)
    try:
        with st.spinner("Loading candles and running independent experiments..."):
            frames=V.load_frames(feed,months,interval,symbols,csvmap)
            cut,summary,trades,monthly=V.run_experiments(frames,rr=rr,sl_atr=sl,cost_bps=cost,max_per_day=int(max_day),stop_after_losses=int(loss_stop))
            st.session_state["v3_index_trades"] = trades.copy()
            st.session_state.pop("v3_downloaded_options_df", None)
            st.session_state.pop("v3_downloaded_options_csv", None)
            st.session_state.pop("v3_downloaded_options_logs", None)
        st.success(f"Loaded {sum(len(x) for x in frames.values()):,} candles. Chronological out-of-sample starts {cut.date()}.")
        st.info("All indicators are causal; signals use closed candles and fills occur at the next candle open. Same-candle stop/target ambiguity is resolved stop-first. Breakeven is enabled at +1R.")
        if not summary.empty:
            st.subheader("Train vs untouched out-of-sample")
            st.dataframe(summary,use_container_width=True,hide_index=True)
            oos=summary[summary['sample']=='OUT_OF_SAMPLE'].copy()
            if not oos.empty:
                st.subheader("Out-of-sample net R by experiment")
                st.plotly_chart(px.bar(oos,x="experiment",y="net_R",color="market",barmode="group"),use_container_width=True)
        if not monthly.empty:
            st.subheader("Month-by-month consistency")
            st.dataframe(monthly,use_container_width=True,hide_index=True)
        if not trades.empty:
            st.subheader("Trade ledger")
            st.dataframe(trades,use_container_width=True,hide_index=True)
            st.download_button("Download V3 trades CSV",trades.to_csv(index=False).encode(),"smt_v3_trades.csv","text/csv")
        st.download_button("Download summary CSV",summary.to_csv(index=False).encode(),"smt_v3_summary.csv","text/csv")
        st.download_button("Download monthly CSV",monthly.to_csv(index=False).encode(),"smt_v3_monthly.csv","text/csv")
        st.caption("Do not select parameters by best test-set result. Use train for development, keep OOS untouched, then run rolling walk-forward and paper trading. Index R is not option-premium P&L.")
        if not trades.empty:
            st.subheader("Index cost sensitivity (proxy only)")
            sens = V.cost_sensitivity(trades, [0.0, 2.5, 5.0, 10.0, 15.0])
            st.dataframe(sens, use_container_width=True, hide_index=True)
            st.caption("This reprices the same index signals at different round-trip basis-point assumptions. It is not a CE/PE charge estimate.")
    except Exception as e:
        st.exception(e)
else:
    st.info("Choose Upstox or CSV data, select NIFTY/BANKNIFTY/SENSEX and click Run V3 experiments. Your existing V1 live dashboard is unchanged.")

st.divider()
st.subheader("Actual CE/PE premium validation — required before live use")
st.write("The index experiments generate directional signals only. This downloader retrieves actual option-contract OHLC candles; it does not create option P&L from index points and it never places orders.")

st.divider()
st.header("Options Premium Lab — CE / PE buying")
st.warning("Historical expired-option downloads require Upstox Plus. The downloader checks this automatically. Upstox candle endpoints provide OHLC/volume/OI, not historical bid/ask quotes; the premium backtest therefore uses your configured fallback spread unless you upload quote data separately.")
with st.expander("Required options CSV format", expanded=False):
    st.write("One row per 5-minute option candle. Required columns: `timestamp, market, expiry, strike, option_type, open, high, low, close`. The downloader also writes `volume`, `oi`, `instrument_key`, `trading_symbol`, and `lot_size`. Optional `bid` and `ask` can be added from a separate quote source.")
    sample = pd.DataFrame(columns=["timestamp", "market", "expiry", "strike", "option_type", "open", "high", "low", "close", "volume", "oi", "instrument_key", "trading_symbol", "lot_size", "bid", "ask"])
    st.download_button("Download options CSV template", sample.to_csv(index=False).encode("utf-8"), "options_5m_template.csv", "text/csv")

index_trades = st.session_state.get("v3_index_trades", pd.DataFrame())
if index_trades.empty:
    st.info("First run the Index Research Lab above. The downloader uses those V3 signal timestamps and index entry prices to select relevant option contracts.")

with st.expander("Automatic Upstox 5-minute CE/PE CSV downloader", expanded=True):
    dc1, dc2, dc3 = st.columns(3)
    with dc1:
        download_markets = st.multiselect("Markets to download", ["NIFTY", "BANKNIFTY", "SENSEX"], default=["NIFTY", "BANKNIFTY", "SENSEX"], key="opt_dl_markets")
    with dc2:
        download_months = st.select_slider("Historical window (months)", options=[1, 2, 3, 4, 5, 6], value=6, key="opt_dl_months")
    with dc3:
        strike_band = st.select_slider("Extra strikes around nearest ATM", options=[0, 1, 2, 3], value=0, key="opt_dl_strike_band")
    st.caption("The downloader uses V3 index signal dates, selects the nearest available expiry and nearest listed strike for each signal, and downloads both CE and PE at that strike. Extra strike steps are optional and increase API calls substantially. A local contract cache allows interrupted runs to resume.")
    if st.button("Check Upstox access and download options CSV", type="primary", disabled=index_trades.empty or not download_markets):
        bar = st.progress(0.0)
        status = st.empty()
        try:
            downloader = UpstoxOptionsDownloader()
            downloaded, messages = downloader.download(
                index_trades, download_markets, months=int(download_months),
                strike_band_steps=int(strike_band), output_csv="data/options/options_5m.csv",
                progress=lambda fraction, message: (bar.progress(float(fraction)), status.write(message)),
            )
            st.session_state["v3_downloaded_options_df"] = downloaded
            st.session_state["v3_downloaded_options_csv"] = downloaded.to_csv(index=False).encode("utf-8")
            st.session_state["v3_downloaded_options_logs"] = messages
            st.success(f"Downloaded {len(downloaded):,} option candles. CSV is ready for the Options Premium Lab.")
        except UpstoxPlusRequired as exc:
            st.error(str(exc))
            st.info("Check your Upstox account's Plus entitlement. If you do not have Plus, this expired-contract history route cannot retrieve the past six months of expired CE/PE candles.")
        except UpstoxDownloadError as exc:
            st.error(str(exc))
        except Exception as exc:
            st.exception(exc)
    if st.session_state.get("v3_downloaded_options_logs"):
        st.caption("Downloader log")
        st.code("\n".join(st.session_state["v3_downloaded_options_logs"]))
    if st.session_state.get("v3_downloaded_options_df") is not None:
        downloaded_df = st.session_state["v3_downloaded_options_df"]
        st.caption(f"Cached download currently in this session: {len(downloaded_df):,} rows")
        st.download_button("Download Upstox CE/PE 5m CSV", st.session_state["v3_downloaded_options_csv"], "options_5m_upstox.csv", "text/csv")

option_file = st.file_uploader("Optional: upload a manual historical options CSV (overrides the automatic download)", type=["csv"], key="v3_options_csv")
raw_options_available = option_file is not None or st.session_state.get("v3_downloaded_options_df") is not None
if option_file is not None:
    st.caption(f"Using uploaded file: {option_file.name}")
elif st.session_state.get("v3_downloaded_options_df") is not None:
    st.caption("Using the automatically downloaded Upstox options candles.")

if raw_options_available:
    with st.form("options_lab_config"):
        c1, c2, c3 = st.columns(3)
        with c1:
            st.subheader("Contract sizing")
            lot_n = st.number_input("NIFTY lot size", min_value=0, max_value=10000, value=0, step=1)
            lot_b = st.number_input("BANKNIFTY lot size", min_value=0, max_value=10000, value=0, step=1)
            lot_s = st.number_input("SENSEX lot size", min_value=0, max_value=10000, value=0, step=1)
            lots = st.number_input("Number of lots per trade", min_value=1, max_value=100, value=1, step=1)
        with c2:
            st.subheader("Premium risk rules")
            stop_pct = st.number_input("Premium stop loss (%)", min_value=1.0, max_value=90.0, value=25.0, step=1.0) / 100.0
            opt_rr = st.select_slider("Premium reward / risk", options=[1.0, 1.2, 1.5, 2.0, 2.5, 3.0], value=2.0)
            spread_pct = st.number_input("Fallback full spread estimate (%)", min_value=0.0, max_value=10.0, value=0.5, step=0.1)
        with c3:
            st.subheader("Costs")
            charges = st.number_input("Estimated all-in charges per lot round trip (₹)", min_value=0.0, max_value=10000.0, value=80.0, step=5.0)
            use_quotes = st.checkbox("Use CSV bid/ask when available", value=True)
            st.caption("Charges are editable estimates, not a verified Upstox contract-note calculation. Confirm current lot sizes and actual charges before relying on results.")
        run_options = st.form_submit_button("Run actual premium backtest", type="primary", disabled=index_trades.empty)
    if run_options:
        lot_sizes = {"NIFTY": int(lot_n), "BANKNIFTY": int(lot_b), "SENSEX": int(lot_s)}
        lot_sizes = {k: v for k, v in lot_sizes.items() if v > 0}
        if not lot_sizes:
            st.error("Enter the current exchange lot size for at least one selected market.")
        else:
            try:
                raw_options = pd.read_csv(option_file) if option_file is not None else st.session_state["v3_downloaded_options_df"].copy()
                opt_trades, opt_summary, opt_skipped = O.backtest_options(index_trades, raw_options, lot_sizes=lot_sizes,
                    lots=int(lots), stop_pct=stop_pct, reward_risk=float(opt_rr),
                    charges_per_lot_roundtrip=float(charges), spread_pct=float(spread_pct), use_bid_ask=use_quotes)
                st.session_state["v3_option_trades"] = opt_trades
                st.session_state["v3_option_summary"] = opt_summary
                st.session_state["v3_option_skipped"] = opt_skipped
            except Exception as exc:
                st.exception(exc)
if "v3_option_summary" in st.session_state:
    st.subheader("Option premium results — actual option OHLC")
    st.dataframe(st.session_state["v3_option_summary"], use_container_width=True, hide_index=True)
    ot = st.session_state.get("v3_option_trades", pd.DataFrame())
    if not ot.empty:
        st.dataframe(ot, use_container_width=True, hide_index=True)
        st.download_button("Download option trades CSV", ot.to_csv(index=False).encode("utf-8"), "smt_v3_option_trades.csv", "text/csv")
    else:
        st.warning("No option trades could be matched. Review the skipped-trade reasons below.")
    skipped = st.session_state.get("v3_option_skipped", pd.DataFrame())
    if not skipped.empty:
        st.subheader("Skipped signal diagnostics")
        st.dataframe(skipped, use_container_width=True, hide_index=True)
