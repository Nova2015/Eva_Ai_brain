"""Evidence-led manufacturing defect diagnosis.

This is a deterministic decision-support catalog, not an autonomous root-cause
certifier. A candidate cause is ranked only by explicitly supplied observations.
Corrective actions are advisory and must be validated against approved process
windows, material data, tooling limits, and qualified engineering review.
"""
from __future__ import annotations

from typing import Any


_SOURCES = {
    "injection_elastron": {
        "title": "Injection Molding Defects and Troubleshooting",
        "organization": "Elastron",
        "url": "https://elastron.com/blog/11-injection-molding-defects-and-troubleshooting/",
    },
    "blow_lyondellbasell": {
        "title": "How to Solve Blow Molding Problems",
        "organization": "LyondellBasell",
        "url": "https://www-old.lyondellbasell.com/492c5b/globalassets/documents/polymers-technical-literature/how-to-solve-blow-molding-problems-6088.pdf",
    },
    "thermo_natureworks": {
        "title": "Thermoforming Troubleshooting Guide (Primarily Thin Gage)",
        "organization": "NatureWorks",
        "url": "https://www.natureworksllc.com/~/media/Technical_Resources/Processing_Guides/ProcessingGuide_Thermoforming-Troubleshooting-Guide_Primarily-Thin-Gage_pdf.pdf",
    },
    "compression_plenco": {
        "title": "BMC Compression Troubleshooting Guide",
        "organization": "Plastics Engineering Company (Plenco)",
        "url": "https://www.plenco.com/plenco_processing_guide/Sect%2021%20BMC%20Compression%20Troubleshooting%20Guide.pdf",
    },
    "compression_acma": {
        "title": "Troubleshooting SMC Compression Molding",
        "organization": "American Composites Manufacturers Association",
        "url": "https://acmanet.org/troubleshooting-smc-compression-molding/",
    },
    "rtm_compositeskn": {
        "title": "Manufacturing Processes: Liquid Composite Molding",
        "organization": "Composites Knowledge Network / SAMPE Canada",
        "url": "https://compositeskn.org/KPC/images/1/1c/Webinar_7_-_Manufacturing_Processes_LCM-Md7hKRtNx46pxP.pdf",
    },
    "cnc_haas": {
        "title": "Mill Chatter - Troubleshooting TG0100",
        "organization": "Haas Automation",
        "url": "https://haascnc.com/service/troubleshooting-and-how/troubleshooting/mill-chatter---troubleshooting.html",
    },
    "cnc_ntm": {
        "title": "Tool Troubleshooting",
        "organization": "NTM Inc.",
        "url": "https://www.ntminc.com/resources/tool-troubleshooting/",
    },
}


def _cause(
    cause_id: str,
    title: str,
    evidence: tuple[str, ...],
    checks: tuple[str, ...],
    actions: tuple[str, ...],
    prevention: tuple[str, ...],
    sources: tuple[str, ...],
) -> dict[str, Any]:
    return {
        "cause_id": cause_id,
        "title": title,
        "evidence": evidence,
        "diagnostic_checks": checks,
        "corrective_actions": actions,
        "preventive_actions": prevention,
        "source_ids": sources,
    }


_CATALOG: dict[str, dict[str, Any]] = {
    "injection_molding": {
        "label": "Injection molding",
        "defects": {
            "short_shot": {
                "label": "Short shot / incomplete fill",
                "description": "Part or cavity features are incompletely filled.",
                "causes": [
                    _cause("insufficient_fill_drive", "Insufficient injection volume, speed, or pressure",
                        ("shot_size_below_baseline", "fill_pressure_below_baseline", "fill_speed_below_baseline"),
                        ("Compare actual shot size, fill pressure, and fill-speed profile with the approved process window.", "Check non-return valve, feed throat, and pressure losses."),
                        ("Restore the validated shot and fill profile only after machine and material checks.",),
                        ("Trend shot size, pressure, and fill time by cavity and material lot.",),
                        ("injection_elastron",)),
                    _cause("restricted_flow_path", "Restricted gate, runner, or thin flow section",
                        ("gate_or_runner_restriction_seen", "defect_at_last_to_fill_region", "flow_path_geometry_changed"),
                        ("Inspect gate and runner dimensions, blockage, and wear.", "Compare the defect location with the last-to-fill region and part wall transitions."),
                        ("Clean or repair confirmed restrictions; review gate or flow-path redesign with tooling engineering.",),
                        ("Include gate and runner inspection in mold maintenance.",),
                        ("injection_elastron",)),
                    _cause("poor_venting_or_freezeoff", "Poor cavity venting or premature melt freeze-off",
                        ("burn_or_air_trap_near_defect", "vent_blockage_seen", "melt_or_mold_temperature_below_approved_window"),
                        ("Inspect vents and trapped-air locations.", "Verify actual melt and mold temperatures against the material supplier's approved window."),
                        ("Restore vent condition; review validated thermal settings before any process change.",),
                        ("Monitor vent cleanliness and actual temperature measurements.",),
                        ("injection_elastron",)),
                ],
            },
            "flash": {
                "label": "Flash",
                "description": "Excess material escapes at parting lines, ejectors, or mold interfaces.",
                "causes": [
                    _cause("clamp_or_pressure_mismatch", "Clamping force is insufficient for cavity pressure",
                        ("flash_at_parting_line", "clamp_force_below_validated_setting", "cavity_pressure_above_baseline"),
                        ("Check actual clamp force, cavity pressure, platen parallelism, and mold seating."),
                        ("Do not raise clamp force blindly; verify machine, mold rating, and approved process limits first.",),
                        ("Trend clamp-force and cavity-pressure data with flash occurrence.",),
                        ("injection_elastron",)),
                    _cause("parting_surface_damage", "Parting surface is damaged, contaminated, or misaligned",
                        ("flash_localized_at_parting_line", "parting_surface_damage_seen", "foreign_material_on_mold_surface"),
                        ("Clean and inspect parting surfaces, alignment, mold wear, and platen parallelism."),
                        ("Remove contamination and repair or align tooling under approved maintenance procedures.",),
                        ("Add parting-surface inspection to setup and preventive maintenance.",),
                        ("injection_elastron",)),
                    _cause("excessive_melt_or_fill_conditions", "Melt temperature or injection conditions are outside the validated window",
                        ("melt_temperature_above_approved_window", "injection_pressure_above_baseline", "injection_speed_above_baseline"),
                        ("Compare actual melt temperature, fill pressure, speed, and transfer point with the approved recipe."),
                        ("Return parameters to the validated process window after confirming material and mold condition.",),
                        ("Lock approved recipes and monitor deviations.",),
                        ("injection_elastron",)),
                ],
            },
        },
    },
    "blow_molding": {
        "label": "Blow molding",
        "defects": {
            "uneven_wall_thickness": {
                "label": "Uneven wall thickness / local thin spots",
                "description": "Wall thickness varies around the blown part or local areas are too thin.",
                "causes": [
                    _cause("parison_program_or_die_alignment", "Parison programming or die centering is incorrect",
                        ("wall_thickness_asymmetry_repeats_same_side", "die_or_mandrel_off_center_seen", "parison_profile_deviation_seen"),
                        ("Map wall thickness around the full circumference and along part height.", "Inspect die and mandrel centering and parison programming."),
                        ("Correct confirmed centering or parison-profile issues using the machine and tooling setup procedure.",),
                        ("Record parison profile and wall-thickness maps during setup approval.",),
                        ("blow_lyondellbasell",)),
                    _cause("parison_temperature_or_hot_spot", "Parison temperature is too high or non-uniform",
                        ("local_parison_hot_spot_seen", "parison_temperature_above_validated_window", "thin_spot_tracks_hot_zone"),
                        ("Measure parison temperature distribution and inspect heater or extrusion temperature uniformity."),
                        ("Correct the confirmed thermal non-uniformity within the material supplier's processing window.",),
                        ("Trend temperature distribution and inspect heating controls.",),
                        ("blow_lyondellbasell",)),
                    _cause("part_geometry_stretch_distribution", "Part geometry creates uneven stretch and material distribution",
                        ("thin_spots_at_long_stretch_regions", "part_geometry_has_sharp_corners", "thin_spot_location_repeats_by_geometry"),
                        ("Compare thickness map with local draw distance, corners, and parison-to-part geometry."),
                        ("Review parison programming, pinch-off, and part geometry with tooling engineering.",),
                        ("Include thickness mapping in design and tooling validation.",),
                        ("blow_lyondellbasell",)),
                ],
            },
            "rough_parison": {
                "label": "Rough / unstable parison surface",
                "description": "Extruded parison has a rough or unstable surface before inflation.",
                "causes": [
                    _cause("melt_flow_instability", "Extrusion shear conditions are causing melt-flow instability",
                        ("roughness_visible_before_mold_close", "extruder_rate_near_operating_limit", "parison_surface_instability_changes_with_output_rate"),
                        ("Observe parison before mold closure and compare extrusion rate with the validated operating range."),
                        ("Have process engineering review output rate and melt conditions against resin and extruder limits.",),
                        ("Trend parison quality against output rate and material lot.",),
                        ("blow_lyondellbasell",)),
                    _cause("material_or_temperature_variation", "Material condition or melt temperature is inconsistent",
                        ("defect_correlates_with_material_lot", "melt_temperature_fluctuates", "material_contamination_suspected"),
                        ("Check material lot, drying or storage requirements, contamination, and actual melt-temperature stability."),
                        ("Quarantine suspect material and verify supplier handling requirements before reuse.",),
                        ("Maintain lot traceability and material-condition checks.",),
                        ("blow_lyondellbasell",)),
                ],
            },
        },
    },
    "thermoforming": {
        "label": "Thermoforming / vacuum forming",
        "defects": {
            "webbing": {
                "label": "Webbing / bridging between cavities",
                "description": "Excess sheet material folds or bridges between mold features.",
                "causes": [
                    _cause("sheet_overheated_or_sagging", "Sheet is too hot or has excessive sag",
                        ("sheet_temperature_above_validated_window", "excessive_sheet_sag_seen", "webbing_changes_with_heating_cycle"),
                        ("Map sheet temperature across heater zones and record sag before forming.", "Verify sheet thickness and material grade."),
                        ("Adjust heating only within the material supplier's validated forming window.",),
                        ("Monitor heater-zone uniformity and sheet sag at setup.",),
                        ("thermo_natureworks",)),
                    _cause("vacuum_delivery_problem", "Vacuum delivery is slow or insufficient",
                        ("vacuum_level_below_validated_target", "vacuum_response_slow", "vacuum_line_blockage_seen"),
                        ("Measure vacuum at the mold during the cycle and inspect holes, lines, filters, and valves."),
                        ("Restore vacuum flow and clear confirmed blockages; validate response time.",),
                        ("Add vacuum-system checks to preventive maintenance.",),
                        ("thermo_natureworks",)),
                    _cause("mold_layout_or_draw_design", "Cavity spacing, draw ratio, or mold geometry promotes webbing",
                        ("webbing_between_adjacent_cavities", "high_draw_ratio_confirmed", "plug_assist_not_used_where_required"),
                        ("Review cavity spacing, draw ratio, radii, draft, and material distribution."),
                        ("Evaluate plug assist, take-up features, mold spacing, or geometry changes with tooling engineering.",),
                        ("Run webbing review during mold design and first-article trials.",),
                        ("thermo_natureworks",)),
                ],
            },
            "blisters": {
                "label": "Blisters / bubbles",
                "description": "Bubbles or blisters appear in the formed sheet or part.",
                "causes": [
                    _cause("sheet_moisture", "Moisture in the sheet or material",
                        ("moisture_test_above_material_limit", "defect_correlates_with_open_storage", "blisters_reduce_after_approved_predrying"),
                        ("Check material supplier moisture limits, storage history, and a representative moisture test."),
                        ("Use only the material supplier's approved drying and storage procedure.",),
                        ("Keep sheet protected and trace material lots and storage exposure.",),
                        ("thermo_natureworks",)),
                    _cause("heating_rate_or_overheating", "Sheet is heated too rapidly or overheated",
                        ("sheet_temperature_above_validated_window", "blisters_cluster_near_hot_zones", "heater_zone_imbalance_measured"),
                        ("Map heater-zone temperatures and verify actual sheet temperature and heating rate."),
                        ("Correct heater uniformity and restore the approved heating profile.",),
                        ("Calibrate temperature controls and periodically map heater zones.",),
                        ("thermo_natureworks",)),
                    _cause("trapped_air_or_venting", "Air is trapped or mold venting is inadequate",
                        ("blister_location_matches_air_trap", "vacuum_holes_blocked", "vent_path_restricted"),
                        ("Inspect vacuum holes and vent paths at the blister location; compare vacuum response across the mold."),
                        ("Clean and restore confirmed vent paths; validate vacuum performance.",),
                        ("Include vent-path inspection in mold maintenance.",),
                        ("thermo_natureworks",)),
                ],
            },
        },
    },
    "compression_molding": {
        "label": "Compression molding",
        "defects": {
            "incomplete_fill": {
                "label": "Incomplete fill / short fill",
                "description": "Charge does not fill the complete mold cavity.",
                "causes": [
                    _cause("charge_mass_or_placement", "Charge mass or placement is incorrect",
                        ("charge_weight_below_specification", "charge_placement_deviation_seen", "short_fill_location_matches_long_flow_path"),
                        ("Weigh charges and compare placement with the approved charge layout.", "Check scale calibration and material batch condition."),
                        ("Restore specified charge weight and placement after confirming the approved material and tool setup.",),
                        ("Record charge weight and placement by cavity and batch.",),
                        ("compression_plenco", "compression_acma")),
                    _cause("premature_cure_or_temperature", "Material cures before cavity filling is complete",
                        ("material_cures_before_full_fill", "mold_temperature_above_validated_window", "material_age_or_shelf_life_out_of_spec"),
                        ("Verify actual mold temperature, material age, cure behavior, and press closing profile."),
                        ("Review cure and temperature conditions against the material supplier's approved processing window.",),
                        ("Control material shelf life and trend actual mold temperature.",),
                        ("compression_plenco", "compression_acma")),
                    _cause("pressure_or_flow_restriction", "Insufficient effective pressure or restricted material flow",
                        ("press_pressure_below_validated_setting", "flow_restriction_seen", "tool_or_platen_deflection_measured"),
                        ("Verify actual press pressure or tonnage, mold condition, flow path, and tool support."),
                        ("Repair confirmed restrictions or tool support issues; validate press settings against tool limits.",),
                        ("Inspect flow paths and verify press condition during maintenance.",),
                        ("compression_acma",)),
                ],
            },
            "blisters_or_voids": {
                "label": "Blisters / porosity / internal voids",
                "description": "Gas pockets or voids are visible on the surface or inside the molded part.",
                "causes": [
                    _cause("moisture_or_volatile_content", "Moisture or volatile material is generating gas",
                        ("material_moisture_above_specification", "defect_correlates_with_material_lot", "blistering_after_demold"),
                        ("Check material moisture, storage, shelf life, and supplier preparation requirements."),
                        ("Quarantine suspect material and follow supplier-approved conditioning instructions.",),
                        ("Maintain controlled material storage and lot traceability.",),
                        ("compression_plenco",)),
                    _cause("air_entrapment_or_venting", "Air is trapped by charge placement or inadequate venting",
                        ("voids_cluster_near_charge_interfaces", "vent_blockage_seen", "charge_layout_traps_air"),
                        ("Section representative parts and map void locations against charge placement and vent locations."),
                        ("Restore verified vent paths and review charge placement or staged closing with process engineering.",),
                        ("Validate vent condition and charge layout during setup approval.",),
                        ("compression_plenco", "compression_acma")),
                    _cause("cure_or_temperature_nonuniformity", "Cure cycle or mold temperature is non-uniform",
                        ("cure_time_below_material_specification", "mold_temperature_nonuniformity_measured", "hardness_or_cure_test_out_of_spec"),
                        ("Measure mold temperature at multiple locations and validate cure using the material's approved test method."),
                        ("Correct confirmed temperature or cure-cycle deviations within supplier-approved limits.",),
                        ("Trend temperature distribution and cure verification results.",),
                        ("compression_plenco",)),
                ],
            },
        },
    },
    "rim_rtm": {
        "label": "RIM / RTM",
        "defects": {
            "dry_spots": {
                "label": "Dry spots / incomplete preform impregnation",
                "description": "Fibers or preform regions remain unsaturated by resin.",
                "causes": [
                    _cause("flow_strategy_or_race_tracking", "Flow strategy or race tracking lets resin reach the outlet before full wet-out",
                        ("resin_reaches_outlet_before_full_wetout", "dry_spot_near_flow_front_boundary", "race_tracking_path_observed"),
                        ("Map flow-front progression and compare inlet, outlet, vent, and dry-spot locations.", "Inspect preform-to-tool gaps and edge sealing."),
                        ("Review inlet/outlet strategy and race-track paths with process and tooling engineering.",),
                        ("Record flow-front observations during validated trials.",),
                        ("rtm_compositeskn",)),
                    _cause("resin_viscosity_or_working_time", "Resin viscosity is too high or available working time is insufficient",
                        ("resin_viscosity_above_supplier_window", "fill_time_approaches_gel_time", "resin_temperature_outside_supplier_window"),
                        ("Verify resin batch, mix ratio, viscosity, temperature, and gel-time data against the supplier's technical data."),
                        ("Do not alter resin chemistry or temperature outside approved supplier limits; investigate material and cycle suitability.",),
                        ("Trace resin batch and record viscosity, temperature, and gel-time measurements.",),
                        ("rtm_compositeskn",)),
                    _cause("preform_compaction_or_blocked_path", "Preform compaction or a blocked flow path restricts permeability",
                        ("preform_compaction_above_process_spec", "flow_path_blockage_seen", "dry_spot_repeats_at_same_preform_feature"),
                        ("Inspect preform thickness, compaction, permeability data, and flow-path obstruction."),
                        ("Correct verified preform or flow-path issues under the approved tooling and layup procedure.",),
                        ("Control preform fit, compaction, and material traceability.",),
                        ("rtm_compositeskn",)),
                ],
            },
            "voids": {
                "label": "Voids / trapped air",
                "description": "Gas or air remains trapped within the composite laminate.",
                "causes": [
                    _cause("venting_or_vacuum_leak", "Venting is inadequate or vacuum sealing leaks",
                        ("vacuum_leak_detected", "vent_blockage_seen", "voids_cluster_at_air_trap"),
                        ("Perform an approved leak test and inspect vent paths and vacuum traces.",),
                        ("Repair confirmed leaks or blocked vents and repeat the approved leak test before production.",),
                        ("Record leak-test results and maintain vent inspection.",),
                        ("rtm_compositeskn",)),
                    _cause("mixing_or_resin_air", "Air is introduced during resin mixing or handling",
                        ("air_bubbles_seen_in_mixed_resin", "mixing_process_deviation_seen", "voids_distributed_without_flow_front_pattern"),
                        ("Inspect mixing, degassing, transfer lines, and resin handling records."),
                        ("Restore the resin supplier's approved mixing and degassing procedure.",),
                        ("Standardize resin handling and record batch and mixing parameters.",),
                        ("rtm_compositeskn",)),
                    _cause("flow_front_encapsulation", "Flow fronts enclose air before it can escape",
                        ("voids_at_flow_front_meeting_regions", "flow_front_arrival_sequence_deviated", "vent_closed_before_air_evacuation"),
                        ("Compare flow-front arrival and vent-closing sequence with the approved process plan."),
                        ("Review flow strategy and vent-closing sequence with process engineering.",),
                        ("Capture flow-front and vent sequence data during process validation.",),
                        ("rtm_compositeskn",)),
                ],
            },
        },
    },
    "cnc_machining": {
        "label": "CNC machining",
        "defects": {
            "chatter": {
                "label": "Chatter / vibration marks",
                "description": "Periodic marks, noise, or vibration appear during cutting.",
                "causes": [
                    _cause("tool_wear_or_damage", "Cutting tool is worn or damaged",
                        ("tool_wear_visible", "cutting_edge_damage_seen", "spindle_load_increased_over_baseline"),
                        ("Inspect cutting edges and tool condition under the toolmaker's inspection criteria.", "Compare spindle load and finish with a known-good tool."),
                        ("Replace or recondition a tool only after confirming wear and tool compatibility.",),
                        ("Use validated tool-life monitoring and record tool changes.",),
                        ("cnc_haas", "cnc_ntm")),
                    _cause("tool_overhang_or_rigidity", "Tool overhang or setup rigidity is inadequate",
                        ("tool_overhang_exceeds_tooling_guidance", "workholding_movement_seen", "fixture_or_machine_rigidity_issue_measured"),
                        ("Measure tool stick-out and inspect holder, fixture, workholding, and machine foundation."),
                        ("Improve rigidity or reduce overhang where geometrically feasible; confirm holder and fixture ratings.",),
                        ("Standardize setup checks and minimize unsupported tool length.",),
                        ("cnc_haas",)),
                    _cause("cutting_parameters_or_resonance", "Cutting engagement or speed/feed excites vibration",
                        ("chatter_changes_with_spindle_speed", "chip_load_outside_toolmaker_guidance", "cutting_engagement_excessive"),
                        ("Review toolmaker-approved speed, feed, engagement, flute count, and toolpath for the material and tool."),
                        ("Conduct a controlled trial within approved tool and machine limits, changing one variable at a time.",),
                        ("Store validated tool/material parameter sets and monitor spindle load.",),
                        ("cnc_haas", "cnc_ntm")),
                ],
            },
            "dimensional_drift": {
                "label": "Dimensional drift / size variation",
                "description": "Part dimensions shift across cycles, tools, or production time.",
                "causes": [
                    _cause("thermal_growth", "Thermal growth changes tool or machine geometry",
                        ("dimension_changes_with_machine_warmup", "spindle_or_part_temperature_rises", "drift_is_time_dependent"),
                        ("Trend dimensions against machine warm-up, spindle temperature, coolant temperature, and cycle time."),
                        ("Use the machine builder's approved warm-up and thermal compensation procedures.",),
                        ("Monitor thermal state and establish a validated warm-up routine.",),
                        ("cnc_ntm",)),
                    _cause("tool_wear_or_offset", "Tool wear or offset management causes progressive size change",
                        ("dimension_drift_tracks_tool_life", "tool_wear_visible", "offset_changes_correlate_with_drift"),
                        ("Measure tool wear and compare offset history with in-process and final inspection results."),
                        ("Correct tool-life or offset issues using the approved setup and inspection procedure.",),
                        ("Trend tool life, offsets, and measured dimensions by tool and batch.",),
                        ("cnc_ntm",)),
                    _cause("workholding_or_datum_instability", "Workholding, datum, or setup repeatability is unstable",
                        ("part_movement_or_clamp_shift_seen", "datum_repeatability_failed", "variation_changes_after_reclamp"),
                        ("Verify datum repeatability, clamping sequence, fixture condition, and probe or measurement system calibration."),
                        ("Repair or standardize the fixture and datum procedure; verify with repeat measurements.",),
                        ("Use setup verification and periodic fixture inspection.",),
                        ("cnc_ntm",)),
                ],
            },
        },
    },
}


def _non_empty_string(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty string")
    return value.strip()


def list_diagnosis_catalog(process_id: str | None = None) -> dict[str, Any]:
    """Return supported processes, defects, and evidence keys without internal mutability."""
    if process_id is not None:
        process_id = _non_empty_string(process_id, "process_id")
        if process_id not in _CATALOG:
            raise KeyError("Manufacturing process not found")
        processes = {process_id: _CATALOG[process_id]}
    else:
        processes = _CATALOG

    result: dict[str, Any] = {"processes": []}
    for key, process in processes.items():
        defects = []
        for defect_key, defect in process["defects"].items():
            evidence_keys = sorted({
                evidence
                for cause in defect["causes"]
                for evidence in cause["evidence"]
            })
            defects.append({
                "defect_code": defect_key,
                "label": defect["label"],
                "description": defect["description"],
                "evidence_options": evidence_keys,
            })
        result["processes"].append({
            "process_id": key,
            "label": process["label"],
            "defects": defects,
        })
    return result


def diagnose_manufacturing_problem(
    *,
    process_id: str,
    defect_code: str,
    observed_evidence: list[str],
    workspace_id: str,
    owner_id: str,
    actor_id: str,
    refuted_evidence: list[str] | None = None,
) -> dict[str, Any]:
    """Rank causes using observed and explicitly refuting evidence; never confirm a root cause."""
    process_id = _non_empty_string(process_id, "process_id")
    defect_code = _non_empty_string(defect_code, "defect_code")
    workspace_id = _non_empty_string(workspace_id, "workspace_id")
    owner_id = _non_empty_string(owner_id, "owner_id")
    actor_id = _non_empty_string(actor_id, "actor_id")
    if actor_id != owner_id:
        raise PermissionError("Only the authenticated data owner may run diagnosis in this workspace")
    if process_id not in _CATALOG:
        raise KeyError("Manufacturing process not found")

    process = _CATALOG[process_id]
    if defect_code not in process["defects"]:
        raise KeyError("Defect not found for the selected manufacturing process")
    if not isinstance(observed_evidence, list):
        raise ValueError("observed_evidence must be a list")
    if any(not isinstance(item, str) or not item.strip() for item in observed_evidence):
        raise ValueError("observed_evidence entries must be non-empty strings")
    if len(set(observed_evidence)) != len(observed_evidence):
        raise ValueError("observed_evidence must not contain duplicates")
    if refuted_evidence is None:
        refuted_evidence = []
    if not isinstance(refuted_evidence, list):
        raise ValueError("refuted_evidence must be a list")
    if any(not isinstance(item, str) or not item.strip() for item in refuted_evidence):
        raise ValueError("refuted_evidence entries must be non-empty strings")
    if len(set(refuted_evidence)) != len(refuted_evidence):
        raise ValueError("refuted_evidence must not contain duplicates")
    if set(observed_evidence) & set(refuted_evidence):
        raise ValueError("Evidence cannot be both observed and refuted")

    defect = process["defects"][defect_code]
    allowed = {
        evidence
        for cause in defect["causes"]
        for evidence in cause["evidence"]
    }
    supplied = set(observed_evidence)
    refuted = set(refuted_evidence)
    unknown = (supplied | refuted) - allowed
    if unknown:
        raise ValueError("Unsupported evidence for selected defect: " + ", ".join(sorted(unknown)))

    candidates = []
    for cause in defect["causes"]:
        required = set(cause["evidence"])
        matched = sorted(required & supplied)
        contradicted = sorted(required & refuted)
        missing = sorted(required - supplied - refuted)
        candidates.append({
            "cause_id": cause["cause_id"],
            "title": cause["title"],
            "matched_evidence": matched,
            "refuted_evidence": contradicted,
            "missing_evidence": missing,
            "evidence_match_count": len(matched),
            "evidence_refuted_count": len(contradicted),
            "evidence_total": len(required),
            "support_level": (
                "mixed_evidence" if matched and contradicted
                else "contradicted_by_evidence" if contradicted
                else "stronger_evidence_match" if matched and not missing
                else "partial_evidence_match" if matched
                else "no_matching_evidence"
            ),
            "diagnostic_checks": list(cause["diagnostic_checks"]),
            "corrective_actions": list(cause["corrective_actions"]),
            "preventive_actions": list(cause["preventive_actions"]),
            "sources": [
                {"source_id": source_id, **_SOURCES[source_id]}
                for source_id in cause["source_ids"]
            ],
        })
    candidates.sort(
        key=lambda item: (
            item["evidence_match_count"],
            -item["evidence_refuted_count"],
            item["evidence_match_count"] / item["evidence_total"],
        ),
        reverse=True,
    )
    matched_count = sum(item["evidence_match_count"] for item in candidates)
    refuted_count = sum(item["evidence_refuted_count"] for item in candidates)
    conflicts_detected = refuted_count > 0
    return {
        "analysis_type": "manufacturing_problem_diagnosis",
        "catalog_version": "eva-manufacturing-diagnosis-0.2.0",
        "process_id": process_id,
        "process": process["label"],
        "defect_code": defect_code,
        "defect": defect["label"],
        "workspace_id": workspace_id,
        "status": (
            "evidence_supported_candidates" if matched_count
            else "evidence_conflicts_detected" if conflicts_detected
            else "insufficient_evidence"
        ),
        "root_cause_confirmed": False,
        "ranking_method": "deterministic_positive_and_refuting_observed_evidence_not_probability",
        "observed_evidence": sorted(supplied),
        "refuted_evidence": sorted(refuted),
        "evidence_conflicts_detected": conflicts_detected,
        "evidence_rules": (
            "Use refuted_evidence only when a relevant diagnostic check was actually performed and the condition was not found. "
            "Unknown, unavailable, or unmeasured conditions must remain in missing_evidence; absence of data is not refuting evidence."
        ),
        "possible_causes": candidates,
        "next_step": (
            "Resolve the listed evidence conflicts, then run the diagnostic checks for the highest-ranked candidates before selecting a corrective action."
            if matched_count and conflicts_detected
            else "Run the listed diagnostic checks for the highest-ranked candidates and record measured results before selecting a corrective action."
            if matched_count
            else "Review the refuting observations and collect additional diagnostic evidence; the current observations do not support ranking a cause."
            if conflicts_detected
            else "Collect the listed diagnostic evidence first; the current observations do not support ranking a cause."
        ),
        "safety_boundary": (
            "Advisory decision support only. Do not change machine, pressure, temperature, speed, feed, cure, or material settings from this output alone. "
            "Validate against the approved process window, machine/tool limits, material supplier data, and qualified engineering review."
        ),
        "execution_performed": False,
        "engineering_approval": "not_granted",
    }
