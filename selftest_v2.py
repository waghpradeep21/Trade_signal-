"""Small deterministic checks for V2 execution assumptions."""
import pandas as pd
import smt_v2 as v2
idx=pd.date_range("2026-01-05 09:30",periods=5,freq="5min",tz="Asia/Kolkata")
d=pd.DataFrame({"open":[100,100,100,100,100],"high":[101,101,104,101,101],"low":[99,99,98,99,99],
                "close":[100,100,101,100,100],"atr":[2,2,2,2,2],"v2_long":[False,True,False,False,False],
                "v2_short":[False,False,False,False,False]},index=idx)
t=v2.simulate(d,"nifty","trend",v2.V2Config(rr=1,cost_bps=0,sl_atr_buffer=.15,max_risk_atr=1.8,cooldown_bars=0))
assert len(t)==1, t
assert t.iloc[0].entry_time==idx[2], t.iloc[0]
assert t.iloc[0].entry==100, t.iloc[0]
assert t.iloc[0].reason=="SL", t.iloc[0]
assert abs(t.iloc[0].exit-98.7)<1e-8, t.iloc[0]
print("SMT V2 self-test PASS: next-bar open fill and stop-first same-bar handling")
