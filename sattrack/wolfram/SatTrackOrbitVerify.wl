(* SatTrack v2 — Wolfram Cloud APIFunction for Orbit SSA & CAM Verification *)
(* Deploy: wolframscript -file SatTrackOrbitVerify.wl *)
(* Computes exact 2D Foster/Chan Pc via NIntegrate + Vis-Viva speed + CW CAM delta-v. *)

Begin["SatTrackOrbitVerify`"];

mu = SetPrecision[398600.4418, 50];
reKm = SetPrecision[6371.0, 50];

verifyOrbit[assoc_Association] := Module[
  {missKm, missM, altKm, hbrM, sx, sy, leadH, targetMissKm, rOrb, vCirc, camDv, pcVal, vals, digest},
  missKm = SetPrecision[Max[0, Lookup[assoc, "miss_distance_km", 0]], 50];
  missM = missKm*1000;
  altKm = SetPrecision[Max[160, Lookup[assoc, "altitude_km", 550]], 50];
  hbrM = SetPrecision[Max[0.1, Lookup[assoc, "hbr_m", 20]], 50];
  leadH = SetPrecision[Max[0.5, Lookup[assoc, "lead_time_hours", 24]], 50];
  targetMissKm = SetPrecision[Max[missKm, Lookup[assoc, "target_miss_km", 5]], 50];
  sx = Lookup[assoc, "sigma_x_m", Null];
  sy = Lookup[assoc, "sigma_y_m", Null];

  rOrb = reKm + altKm;
  vCirc = Sqrt[mu/rOrb];
  camDv = Max[0, (targetMissKm - missKm)*1000]/(3*leadH*3600);

  pcVal = If[NumericQ[sx] && NumericQ[sy] && sx > 0 && sy > 0,
    NIntegrate[
      r/(2*Pi*sx*sy)*Exp[-0.5*(((missM + r*Cos[th])/sx)^2 + (r*Sin[th]/sy)^2)],
      {r, 0, hbrM}, {th, 0, 2*Pi}, PrecisionGoal -> 10
    ],
    Null
  ];

  vals = <|
    "reported_miss_km" -> N[missKm, 10],
    "circular_speed_km_s" -> N[vCirc, 10],
    "cam_delta_v_m_s" -> N[camDv, 10],
    "foster_pc" -> If[pcVal === Null, Null, N[pcVal, 12]]
  |>;

  digest = IntegerString[Hash[ExportString[vals, "RawJSON"], "SHA256"], 16, 64];
  <|
    "engine" -> "wolfram-cloud-apifunction",
    "precision_digits" -> 50,
    "values" -> vals,
    "digest" -> digest
  |>
];

orbitApi = APIFunction[
  {},
  Module[{expectedKey, gotKey, parsed},
    expectedKey = Environment["SATTRACK_WOLFRAM_KEY"];
    gotKey = Lookup[HTTPRequestData["Headers"], "x-sattrack-key", ""];
    If[StringQ[expectedKey] && expectedKey =!= "" && gotKey =!= expectedKey,
      Return[HTTPResponse["Unauthorized", <|"StatusCode" -> 401|>]]
    ];
    parsed = ImportString[HTTPRequestData["Body"], "RawJSON"];
    ExportString[verifyOrbit[parsed], "RawJSON"]
  ] &,
  "RawJSON"
];

End[];

deployed = CloudDeploy[SatTrackOrbitVerify`orbitApi, "sattrack/verify-orbit-v1", Permissions -> "Public"];
Print["Deployed SatTrack Orbit Verifier: ", deployed];
