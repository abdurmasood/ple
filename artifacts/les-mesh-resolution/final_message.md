Delivered `/filesystem/CFDME-2025-041_resolution_note_revA.docx` — a 5-page peer-review technical note ready to put in front of Marguerite Falk, PE (AZ PE #42798) addressing Checklist Item 4 strictly from existing file-server records (no new CFD runs).

### Summary of Findings in the Note

1. **Plume Resolution Index ($D^*/\Delta x$), Underlying $D^*$ and $\Delta x$, and Band Status (§1):**
   - Phase 1 Report rev B rests on the fluid-only fine grid `CFDME-2025-041/case_fine` (`Case/verification/three_grid_study_outputs.txt`, `11,196,000` cells, `t = 40.0 s`).
   - The report's `D*/dx = 7.5` (`7.52`) erroneously used the outer **background** cell size (`dx_bg = 0.5 m`). Inside `fireRefinementZone` (two `snappyHexMesh` refinement levels finer than background), actual fire-region spacing is **`dx_fire = 0.5 m / 4 = 0.125 m`** (confirmed by `checkMesh` min volume `0.001936 m³` → `0.1246 m` and min face area `0.01547 m²` → `0.1244 m`).
   - With `Q_dot = 30.1 MW` and standard sea-level air (`1.204 kg/m³`, `1005 J/(kg·K)`, `293.15 K`, `9.81 m/s²`), the project states `D* = 3.76 m` (exact evaluation is `3.74 m`; under Avra Valley `~750 m` site conditions, `D* = 3.88 m`).
   - **True fire-region `D*/dx` lands at `30.1`** (`29.9` exact standard; **`31.0`** at site conditions) — **NOT meeting the `5–10` band** in `CFDME_QA_Verification_Standard_rev3` §5.1, exceeding it by `> 3×` on the **fine (over-resolved) side**. (Similarly, on the conjugate production mesh in `log.snappyHexMesh_20251009.txt`, `refinementBox_plume` is L4 = `0.250 m` → `D*/dx = 15.0–15.5`, and within `3.00 m` of `plumeSource.eMesh` is L5 = `0.125 m` → `30.1–31.0`.)

2. **What Resolution Acceptance Rests On & Decisions Needed from Marguerite (§2):**
   - With §5.1 not met, resolution acceptance rests **solely on Criterion 5.2 — Pope's resolved-TKE fraction (`84 % ≥ 80 %`, averaged over `20+` puffing cycles)**.
   - **Three explicit decisions are needed from Marguerite** (captured in a ready-to-sign Reviewer Disposition Block on Page 5):
     1. Whether **single-criterion (Pope-only)** acceptance is permissible for this WUI residential deliverable where §5 sets *both* criteria as the default expectation for life-safety/AHJ end use.
     2. Whether to formally **disposition the fine-side `D*/dx > 10` exceedance** on sunk compute (since §5.1 defines `> 10` as a compute-efficiency cap, not under-resolution).
     3. Whether fluid-only `case_fine` suffices for **conditional/interim rev C closure** ahead of Sprint 2 conjugate production LES runs, or whether Item 4 remains open until post-solve Pope confirmation is returned on the `11,214,862`-cell production mesh.

3. **Spatial Consistency of Pope (`84 %`) vs. the $D^*/\Delta x$ Region (§3):**
   - **Relative to the reported `D*/dx = 7.5` (`dx_bg = 0.500 m`): NO.** The centreline probe at `z = 0.75·D* = 2.82 m` above the source top lies squarely inside `fireRefinementZone` (`dx = 0.125 m`, `2,454 m³` cylinder), creating a 4× cell-edge (`64×` volume) mismatch between the two figures paired in Appendix C.
   - **Relative to the actual fire region (`fireRefinementZone`, `dx = 0.125 m`, `D*/dx = 30.1`): YES physically** (inside the continuous-flame core below the `5.4 m` flame length), **subject to three audit gaps**: `three_grid_study_outputs.txt` omits numeric `(x, y, z)` probe coordinates, `snappyHexMeshDict` cylinder bounds, and the simulated wind vector (`Fr = 0.92–2.21`); it is a single-point probe; and the production mesh coarsens to `0.250 m` outside `3.00 m` of `plumeSource` with zero Pope data there.

4. **Site Ambient Conditions & Impact on $D^*$ (§4):**
   - Standard sea-level inputs (`20.0 °C` / `293.15 K`, `1.204 kg/m³`, `101.325 kPa`) **do not represent Avra Valley** (`35–42 °C` / `308.15–315.15 K`, `10–25 %` RH, `~750 m` elevation / `~92.63 kPa`, actual `ρ_∞ = 1.02–1.05 kg/m³`).
   - Because ideal-gas `ρ_∞·T_∞ = p_∞/R`, higher temperature alone cancels at constant pressure, while **`~750 m` elevation lowers `p_∞` by `8.58 %` and increases `D*` by `+3.5 %` to `+3.7 %`** (from `3.74 m` exact standard to **`3.88 m`** dry / `3.87–3.88 m` moist at `10–25 %` RH), nudging `D*/dx` slightly **higher** (`31.0` on `0.125 m`, `15.5` on `0.250 m`).

5. **Can Item 4 Close Now & What Settles It (§5):**
   - **NO — Item 4 cannot close as presented.**
   - **Without new runs (conditional closure for rev C):** (1) retrieve missing `case_fine` files from `borrego` — notably `constant/turbulenceProperties` (the mandatory §3(a) LES SGS closure, Dynamic Smagorinsky vs. WALE, is absent from every Ocotillo file on the server), `system/snappyHexMeshDict`, `system/probes`/`0/U`, and raw `k_res`/`k_sgs` output; (2) obtain Marguerite's signed dispositions on Decisions 1–3; and (3) rewrite the report Verification section ahead of Results with all §§3 and 6 values in the body, the three-grid table moved to an appendix as a sensitivity study (no GCI), corrected `D*` and `dx_fire`, and the §3(d) acceptance sentence citing `CFDME_QA_Verification_Standard_rev3`.
   - **For unconditional final stamped release (`11/07/2025`):** confirm multi-point Pope resolved-TKE (and wall `y+`) post-solve on the actual `11,214,862`-cell conjugate production mesh across the Sprint 2 transient `fireFoam` LES runs. (Checklist Items 2, 3, 5, 6, 7, 9, and 10 also remain open before overall sign-off.)