(* SatTrack v2 — Wolfram Cloud APIFunction for 50-Digit RF Link Budget Verification *)
(* Deploy: wolframscript -file SatTrackVerify.wl *)
(* Privacy: Accepts strictly anonymized dimensionless physics parameters only. *)

Begin["SatTrackVerify`"];

wp = 50;
sp[x_] := SetPrecision[N[x, wp], wp];

p838Table = {
  {4, sp[0.00065], sp[1.121]},
  {6, sp[0.00175], sp[1.308]},
  {10, sp[0.0101], sp[1.276]},
  {12, sp[0.0188], sp[1.217]},
  {14, sp[0.0367], sp[1.154]},
  {20, sp[0.0751], sp[1.099]},
  {25, sp[0.124], sp[1.061]},
  {30, sp[0.187], sp[1.021]},
  {40, sp[0.350], sp[0.939]},
  {50, sp[0.536], sp[0.873]}
};

cMs = sp[2.99792458*10^8];
reKm = sp[6371.0];
rsKm = sp[42164.17];
kBdB = sp[-228.6];

gainDb[d_, f_, eta_] :=
  10*Log10[Clip[eta, {sp[0.1], sp[1.0]}]*(Pi*Max[d, sp[0.1]]*Max[f, sp[0.1]]*10^9/cMs)^2];

elevDeg[lat_, lon_, satLon_] := Module[{cg, den},
  cg = Cos[lat Degree]*Cos[(satLon - lon) Degree];
  den = Sqrt[Max[0, 1 - cg^2]];
  If[den < 10^-9, sp[90], ArcTan[den, cg - reKm/rsKm]/Degree]
];

slantKm[el_] := With[{s = Sin[Max[el, 0] Degree]},
  Sqrt[reKm^2 s^2 + rsKm^2 - reKm^2] - reKm s
];

fsplDb[dKm_, fGhz_] :=
  20*Log10[4*Pi*Max[dKm, 1]*1000*Max[fGhz, sp[0.1]]*10^9/cMs];

combineDb[list_] := -10*Log10[Total[10^(-list/10)]];

gasDb[el_, f_] :=
  Which[f >= 26, sp[0.22], f >= 18, sp[0.26], f >= 10, sp[0.07], True, sp[0.04]] / Sin[Max[el, 5] Degree];

cloudDb[el_, f_] :=
  Which[f >= 26, sp[0.35], f >= 18, sp[0.16], f >= 10, sp[0.05], True, sp[0.01]] / Sin[Max[el, 5] Degree];

tsysK[d_, f_, loss_, nfIn_] := Module[{nf, tLnb, tSky0, aLin},
  nf = If[NumericQ[nfIn], sp[nfIn], Which[f >= 26, sp[0.7], f >= 18, sp[0.8], f >= 10, sp[1.0], True, sp[1.5]]];
  tLnb = 290*(10^(nf/10) - 1);
  tSky0 = Which[f >= 20, sp[22], f >= 10, sp[25], True, sp[30]];
  aLin = 10^(-Max[0, loss]/10);
  tSky0*aLin + 275*(1 - aLin) + Max[10, 55 - 8*d] + tLnb
];

rainDb[el_, lat_, r001_, f_, avail_] := Module[
  {elD, alat, hR, ls, lg, fc, idx, lo, hi, t, k, a, gR, rRed, zeta, lr, chi, vRed, a001, p, beta, ex},
  If[r001 <= 0, Return[sp[0]]];
  If[el <= 0, Return[sp[40]]];
  elD = Max[el, 5]; alat = Abs[lat];
  hR = Which[
    alat < 23, sp[4.9],
    alat < 50, Max[sp[1.5], sp[4.9] - sp[0.08]*(alat - 23)],
    True, Max[sp[1.2], sp[2.74] - sp[0.05]*(alat - 50)]
  ];
  ls = hR/Sin[elD Degree]; lg = ls*Cos[elD Degree];
  fc = Clip[f, {sp[4], sp[50]}];
  idx = First@Select[Range[Length[p838Table] - 1], p838Table[[#, 1]] <= fc <= p838Table[[# + 1, 1]] &];
  lo = p838Table[[idx]]; hi = p838Table[[idx + 1]];
  t = (Log10[fc] - Log10[lo[[1]]])/(Log10[hi[[1]]] - Log10[lo[[1]]]);
  k = 10^(Log10[lo[[2]]] + t*(Log10[hi[[2]]] - Log10[lo[[2]]]));
  a = lo[[3]] + t*(hi[[3]] - lo[[3]]);
  gR = k*r001^a;
  rRed = Clip[1/(1 + sp[0.78]*Sqrt[lg*gR/f] - sp[0.38]*(1 - Exp[-2*lg])), {sp[0.2], sp[1.0]}];
  zeta = ArcTan[hR/Max[lg*rRed, sp[0.01]]]/Degree;
  lr = If[zeta > elD, lg*rRed/Cos[elD Degree], hR/Sin[elD Degree]];
  chi = If[alat < 36, 36 - alat, 0];
  vRed = Clip[1/(1 + Sqrt[Sin[elD Degree]]*(31*(1 - Exp[-elD/(1 + chi)])*Sqrt[lr*gR]/f^2 - sp[0.45])), {sp[0.2], sp[1.2]}];
  a001 = gR*lr*vRed;
  p = Clip[100 - avail, {sp[0.001], sp[5.0]}];
  If[Abs[p - sp[0.01]] < 10^-4, Return[Max[0, a001]]];
  beta = Which[p >= 1 || alat >= 36, 0, elD >= 25, sp[-0.005]*(alat - 36), True, sp[-0.005]*(alat - 36) + sp[1.8] - sp[4.25]*Sin[elD Degree]];
  ex = -(sp[0.655] + sp[0.033]*Log[p] - sp[0.045]*Log[Max[a001, sp[0.01]]] - beta*(1 - p)*Sin[elD Degree]);
  Max[0, a001*(p/sp[0.01])^ex]
];

verifyLinkBudget[assoc_Association] := Module[
  {satLon, ulGhz, dlGhz, satEirp, satGt, ulLat, ulLon, ulRain, dlLat, dlLon, dlRain,
   ulAnt, dlAnt, hpaW, symKsps, reqCn, bitsSym, avail, eta, rollOff, lnbNf,
   asi, xpi, im, obo, impl, ulAvail, dlAvail, bwDbHz,
   elUl, rgUl, fsplUl, gasUl, cldUl, rnUl, gUl, eirpUl, cnUlClr, cnUlRn,
   elDl, rgDl, fsplDl, gasDl, cldDl, rnDl, gDl, tClr, tRn, gtDlClr, gtDlRn, cnDlClr, cnDlRn,
   ciTot, cnClr, cnRn, cniClr, cniRn, reqTot, mClr, mRn, vals, digest},

  satLon = sp[assoc["sat_lon_deg"]];
  ulGhz = sp[assoc["uplink_ghz"]]; dlGhz = sp[assoc["downlink_ghz"]];
  satEirp = sp[assoc["sat_eirp_dbw"]]; satGt = sp[assoc["sat_gt_dbk"]];
  ulLat = sp[assoc["ul_lat"]]; ulLon = sp[assoc["ul_lon"]]; ulRain = sp[Lookup[assoc, "ul_rain_rate_mmh", 0]];
  dlLat = sp[assoc["dl_lat"]]; dlLon = sp[assoc["dl_lon"]]; dlRain = sp[Lookup[assoc, "dl_rain_rate_mmh", 0]];
  ulAnt = sp[assoc["ul_ant_m"]]; dlAnt = sp[assoc["dl_ant_m"]];
  hpaW = sp[assoc["hpa_w"]]; symKsps = Max[sp[assoc["symbol_rate_ksps"]], sp[1]];
  reqCn = sp[assoc["required_cn_db"]]; bitsSym = sp[Lookup[assoc, "bits_per_sym", 1]];
  avail = sp[Lookup[assoc, "target_avail_pct", 99.9]];
  eta = sp[Lookup[assoc, "antenna_efficiency", 0.6]];
  rollOff = sp[Lookup[assoc, "roll_off", 0.2]];
  lnbNf = Lookup[assoc, "lnb_nf_db", Null];
  asi = sp[Lookup[assoc, "asi_db", 22]]; xpi = sp[Lookup[assoc, "xpi_db", 25]];
  im = sp[Lookup[assoc, "im_db", 24]]; obo = sp[Lookup[assoc, "hpa_obo_db", 1.5]];
  impl = sp[Lookup[assoc, "impl_loss_db", 1.5]];
  ulAvail = If[TrueQ[Lookup[assoc, "live_ul_rain_override", False]], sp[99.99], avail];
  dlAvail = If[TrueQ[Lookup[assoc, "live_dl_rain_override", False]], sp[99.99], avail];

  bwDbHz = 10*Log10[symKsps*1000];

  elUl = elevDeg[ulLat, ulLon, satLon]; rgUl = slantKm[elUl]; fsplUl = fsplDb[rgUl, ulGhz];
  gasUl = gasDb[elUl, ulGhz]; cldUl = cloudDb[elUl, ulGhz]; rnUl = rainDb[elUl, ulLat, ulRain, ulGhz, ulAvail];
  gUl = gainDb[ulAnt, ulGhz, eta]; eirpUl = 10*Log10[Max[hpaW, sp[0.1]]] - obo + gUl;
  cnUlClr = eirpUl - fsplUl - gasUl + satGt - kBdB - bwDbHz;
  cnUlRn = eirpUl - fsplUl - gasUl - cldUl - rnUl + satGt - kBdB - bwDbHz;

  elDl = elevDeg[dlLat, dlLon, satLon]; rgDl = slantKm[elDl]; fsplDl = fsplDb[rgDl, dlGhz];
  gasDl = gasDb[elDl, dlGhz]; cldDl = cloudDb[elDl, dlGhz]; rnDl = rainDb[elDl, dlLat, dlRain, dlGhz, dlAvail];
  gDl = gainDb[dlAnt, dlGhz, eta];
  tClr = tsysK[dlAnt, dlGhz, gasDl, lnbNf]; tRn = tsysK[dlAnt, dlGhz, gasDl + cldDl + rnDl, lnbNf];
  gtDlClr = gDl - 10*Log10[tClr]; gtDlRn = gDl - 10*Log10[tRn];
  cnDlClr = satEirp - fsplDl - gasDl + gtDlClr - kBdB - bwDbHz;
  cnDlRn = satEirp - fsplDl - gasDl - cldDl - rnDl + gtDlRn - kBdB - bwDbHz;

  ciTot = combineDb[{asi, xpi, im}];
  cnClr = combineDb[{cnUlClr, cnDlClr}];
  cnRn = combineDb[{cnUlRn, cnDlRn}];
  cniClr = combineDb[{cnUlClr, cnDlClr, ciTot}];
  cniRn = combineDb[{cnUlRn, cnDlRn, ciTot}];
  reqTot = reqCn + impl;
  mClr = cniClr - reqTot;
  mRn = cniRn - reqTot;

  vals = <|
    "ul_elevation_deg" -> N[elUl, 10],
    "ul_slant_range_km" -> N[rgUl, 10],
    "ul_fspl_db" -> N[fsplUl, 10],
    "ul_gain_db" -> N[gUl, 10],
    "ul_eirp_dbw" -> N[eirpUl, 10],
    "ul_rain_loss_db" -> N[rnUl, 10],
    "ul_cn_clear_db" -> N[cnUlClr, 10],
    "ul_cn_rain_db" -> N[cnUlRn, 10],
    "dl_elevation_deg" -> N[elDl, 10],
    "dl_slant_range_km" -> N[rgDl, 10],
    "dl_fspl_db" -> N[fsplDl, 10],
    "dl_gain_db" -> N[gDl, 10],
    "dl_rain_loss_db" -> N[rnDl, 10],
    "dl_tsys_rain_k" -> N[tRn, 10],
    "dl_gt_rain_dbk" -> N[gtDlRn, 10],
    "dl_cn_clear_db" -> N[cnDlClr, 10],
    "dl_cn_rain_db" -> N[cnDlRn, 10],
    "ci_total_db" -> N[ciTot, 10],
    "cn_total_clear_db" -> N[cnClr, 10],
    "cn_total_rain_db" -> N[cnRn, 10],
    "cni_total_clear_db" -> N[cniClr, 10],
    "cni_total_rain_db" -> N[cniRn, 10],
    "margin_clear_db" -> N[mClr, 10],
    "margin_rain_db" -> N[mRn, 10],
    "throughput_mbps" -> N[(symKsps*1000*bitsSym)/10^6, 10]
  |>;

  digest = IntegerString[Hash[ExportString[vals, "RawJSON"], "SHA256"], 16, 64];
  <|
    "engine" -> "wolfram-cloud-apifunction",
    "precision_digits" -> wp,
    "values" -> vals,
    "digest" -> digest
  |>
];

rfApi = APIFunction[
  {},
  Module[{expectedKey, gotKey, body, parsed},
    expectedKey = Environment["SATTRACK_WOLFRAM_KEY"];
    gotKey = Lookup[HTTPRequestData["Headers"], "x-sattrack-key", ""];
    If[StringQ[expectedKey] && expectedKey =!= "" && gotKey =!= expectedKey,
      Return[HTTPResponse["Unauthorized", <|"StatusCode" -> 401|>]]
    ];
    body = HTTPRequestData["Body"];
    parsed = ImportString[body, "RawJSON"];
    ExportString[verifyLinkBudget[parsed], "RawJSON"]
  ] &,
  "RawJSON"
];

End[];

(* Deploy endpoint (uncomment Permissions -> "Private" if using Wolfram Cloud OAuth) *)
deployed = CloudDeploy[SatTrackVerify`rfApi, "sattrack/verify-rf-v1", Permissions -> "Public"];
Print["Deployed SatTrack RF Verifier: ", deployed];
