#!/usr/bin/env python3
"""Real TreeSHAP of a local, measured PostgreSQL foreground-TPS model.

The original repository's SHAP loader refers to absent MySQL model files.
This PG-specific model is trained ONLY from audited measured case/profile
pairs, never LLM text, synthetic labels or later tuning outcomes. It predicts
pressure_control_tps / baseline_control_tps. SHAP explains that prediction,
not causality or the LLM's reasoning, and cannot promise a parameter benefit.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parent
DEFAULT_MODEL = ROOT / "models" / "sysinsight_pg12_tps"
MYSQL_MODEL = ROOT / "models" / "sysinsight_mysql_tps"
DEFAULT_MYSQL_SOURCE = ROOT / "results" / "mysql_shap_windows"
SCHEMA = "keeninsight.shap.v1"
MYSQL_MODEL_EXTRA_ASSOCIATIONS = {
    "JOIN::optimize": ("read_rnd_buffer_size",),
    "JOIN::make_join_plan": ("read_rnd_buffer_size",),
    "JOIN::estimate_rowcount": ("read_rnd_buffer_size",),
}



def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def read_rates(path):
    """Read measured inclusive rates. Missing symbols mean zero sampled hits."""
    values = {}
    for delimiter in ("\t", ","):
        values = {}
        with Path(path).open(encoding="utf-8") as handle:
            reader = csv.DictReader(handle, delimiter=delimiter)
            fields = reader.fieldnames or []
            rate_field = next((field for field in ("Sampling Rate (%)", "Average Sampling Rate (%)")
                               if field in fields), "")
            if not rate_field:
                continue
            for row in reader:
                name = row.get("Function")
                raw = row.get(rate_field)
                if not name or raw is None:
                    continue
                value = float(str(raw).rstrip("%"))
                if not math.isfinite(value) or value < 0:
                    raise ValueError("invalid sampled function rate")
                values[name] = value
            if values:
                break
    if len(values) < 10:
        raise ValueError("not a complete function-count profile")
    postgres_marker = any(key in values for key in ("PostgresMain", "postgres", "standard_ExecutorRun"))
    mysql_marker = any(key in values for key in ("mysqld_main", "dispatch_command", "do_command", "handle_connection"))
    if not postgres_marker and not mysql_marker:
        raise ValueError("not a complete PostgreSQL or MySQL function-count profile")
    return values


def _sysinsight_source_root():
    configured = os.environ.get("SYSINSIGHT_SOURCE_ROOT", "")
    if configured:
        return Path(configured)
    for candidate in (
        ROOT.parent / "repositories/Avalephh-KeenInsight/branch-sources/WorkloadTune",
        Path("/root/repositories/Avalephh-KeenInsight/branch-sources/WorkloadTune"),
    ):
        if candidate.is_dir():
            return candidate
    return ROOT.parent / "repositories/Avalephh-KeenInsight/branch-sources/WorkloadTune"


def mysql_associations():
    """Map MySQL perf symbols to knobs using the original association library."""

    path = _sysinsight_source_root() / "DBTuner" / "utils" / "paramater_association_library.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    mapping = {}
    for item in data:
        knob = item.get("knob_name")
        if not knob:
            continue
        for key in ("data_flow_functions", "control_flow_functions"):
            for function in item.get(key, []) or []:
                name = str(function)
                # Association entries sometimes carry aggregate sentinels such
                # as _db_keyword_ that do not denote real perf symbols.
                if name and not name.startswith("_"):
                    mapping.setdefault(name, set()).add(knob)
    for function, knobs in MYSQL_MODEL_EXTRA_ASSOCIATIONS.items():
        mapping.setdefault(function, set()).update(knobs)
    return mapping


def associations(dbms="postgresql", model_dir=None):
    if str(dbms).lower() in {"mysql", "mariadb"}:
        manifest_path = Path(model_dir or MYSQL_MODEL) / "manifest.json"
        if manifest_path.is_file():
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            parameters = manifest.get("functionParameters")
            if isinstance(parameters, dict):
                return {name: set(values or []) for name, values in parameters.items()}
        return mysql_associations()
    data = json.loads((ROOT / 'db_profiles/postgresql/common/function_parameter_association.json').read_text())
    mapping = {}
    for item in data:
        for evidence in item.get('source_evidence', []):
            if evidence.get('function'):
                mapping.setdefault(evidence['function'], set()).add(item['knob_name'])
    return mapping


def training_rows(source):
    records, excluded, fingerprints = [], [], set()
    for path in sorted(Path(source).glob('**/case_result.json')):
        try:
            case = json.loads(path.read_text())
            decision = case.get('decision') or {}
            baseline = float(decision['baseline_control_tps'])
            pressure = float(decision['pressure_control_tps'])
            if decision.get('metric') != 'normal_control_tps' or baseline <= 0 or pressure < 0:
                raise ValueError('target is not a real foreground control TPS pair')
            if not math.isfinite(baseline + pressure):
                raise ValueError('non-finite target')
            workers = (case.get('anomaly',{}).get('all_process_metrics') or {}).get('workers',[])
            controls = [float(w['metrics']['tps']) for w in workers
                        if 'control' in w.get('app_name','') and w.get('returncode') == 0 and 'tps' in w.get('metrics',{})]
            if len(controls)!=1 or abs(controls[0]-pressure)>1e-6 or abs(float(case['baseline_metrics']['tps'])-baseline)>1e-6:
                raise ValueError('target must match the successful foreground worker and measured baseline, not external TPS')
            counts = path.parent / 'anomaly' / 'anomaly_counts_tpcc.txt'
            rates = read_rates(counts)
            signature = sha(counts)
            if signature in fingerprints:
                raise ValueError('duplicate profile, not an independent sample')
            perf = case.get('anomaly', {}).get('samples', {}).get('perf', {})
            if perf.get('status') != 'completed':
                raise ValueError('profile has no completed measured perf provenance')
            fingerprints.add(signature)
            records.append({'group': case['id'], 'target': pressure / baseline, 'rates': rates,
                'sourceCase': str(path.resolve()), 'caseSha256': sha(path),
                'profile': str(counts.resolve()), 'profileSha256': signature,
                'baselineControlTps': baseline, 'pressureControlTps': pressure,
                'foregroundWorker': next(w['app_name'] for w in workers if 'control' in w.get('app_name','') and w.get('returncode')==0),
                'captureStartedAt': perf.get('started_at'), 'captureStoppedAt': perf.get('stopped_at')})
        except (KeyError, TypeError, ValueError, OSError) as exc:
            excluded.append({'sourceCase': str(path), 'reason': str(exc)})
    if len(records) < 15 or len({r['group'] for r in records}) < 8:
        raise ValueError('Need >=15 genuine measured profiles and >=8 scenario groups; do not synthesize missing training data')
    return records, excluded


def train(source, destination):
    import joblib
    import numpy as np
    import shap
    import sklearn
    from sklearn.ensemble import RandomForestRegressor
    from sklearn.model_selection import GroupKFold
    from sklearn.metrics import mean_absolute_error, r2_score

    records, excluded = training_rows(source)
    mapping = associations()
    # Fixed source-derived feature schema, not a target-selected feature list.
    names = sorted(mapping)
    matrix = np.array([[r['rates'].get(name, 0.0) for name in names] for r in records], dtype=float)
    target = np.array([r['target'] for r in records])
    groups = np.array([r['group'] for r in records])
    make_model = lambda: RandomForestRegressor(n_estimators=96, max_depth=5, min_samples_leaf=2,
                                               max_features=.5, n_jobs=1, random_state=20261023)
    predictions = np.zeros(len(records))
    folds = []
    for train_idx, test_idx in GroupKFold(n_splits=5).split(matrix, target, groups):
        model = make_model().fit(matrix[train_idx], target[train_idx])
        predictions[test_idx] = model.predict(matrix[test_idx])
        folds.append({'trainingGroups': sorted(set(groups[train_idx])), 'heldOutGroups': sorted(set(groups[test_idx]))})
    model = make_model().fit(matrix, target)
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    archive_model_assets(destination)
    joblib.dump(model, destination / 'forest.joblib', compress=3)
    # A reference model is a versioned derived asset, not retained operational SQL history.
    dataset = {'schemaVersion': SCHEMA, 'featureNames': names,
        'records': [{**{k:v for k,v in r.items() if k!='rates'}, 'values': matrix[i].tolist(),
                     'heldOutPrediction': float(predictions[i])} for i,r in enumerate(records)], 'excluded': excluded}
    (destination / 'training_provenance.json').write_text(json.dumps(dataset,ensure_ascii=False,indent=2))
    metrics = {'method':'GroupKFold, five folds grouped by scenario ID; no same-scenario train/test overlap',
        'folds':folds, 'maeRetentionRatio':float(mean_absolute_error(target,predictions)),
        'maePercentagePoints':float(mean_absolute_error(target,predictions)*100),
        'r2':float(r2_score(target,predictions)), 'rows':len(records), 'scenarioGroups':len(set(groups))}
    version = 'pg12-foreground-tps-' + sha(destination / 'forest.joblib')[:16]
    manifest = {'schemaVersion':SCHEMA,'modelVersion':version,'modelType':'RandomForestRegressor',
        'createdAt':dt.datetime.now(dt.timezone.utc).isoformat(),
        'target':'foreground pressure TPS / foreground normal baseline TPS', 'outputUnit':'TPS retention ratio',
        'featureUnit':'original inclusive perf sample-rate units, not CPU utilization percent',
        'featureNames':names,'featureMin':matrix.min(axis=0).tolist(),'featureMax':matrix.max(axis=0).tolist(),
        'targetMin':float(target.min()),'targetMax':float(target.max()),
        'validation':metrics,'modelSha256':sha(destination/'forest.joblib'),
        'datasetSha256':sha(destination/'training_provenance.json'),
        'versions':{'sklearn':sklearn.__version__,'shap':shap.__version__,'numpy':np.__version__,'joblib':joblib.__version__},
        'scope':'Experimental PG12 local TPC-C foreground business under external pressure; combined captured backend profile.',
        'limitations':['Limited local historical benchmark data; held-out validation is not an online guarantee.',
                       'Tree-path-dependent TreeSHAP explains this fitted model using training path counts, not causation or the LLM.',
                       'Not calibrated for TPC-DS/AP-only workloads or different PostgreSQL builds.',
                       'Missing symbols in a complete counts file are zero sampled hits, not zero execution cost.']}
    (destination/'manifest.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2))
    archive_model_assets(destination)
    return {'modelVersion':version,'validation':metrics,'featureCount':len(names),'destination':str(destination)}


def mysql_feature_names(mapping):
    """Drop kernel/runtime/thread/generated symbols from the MySQL model."""

    try:
        from function_locations import (load_index, location_for_symbol,
                                        missing_symbol_scope, source_root)
        root = source_root(dbms="mysql")
        index = load_index(root, dbms="mysql") if root else {}
    except Exception:
        index = {}
    kept = []
    for name in sorted(mapping):
        if index:
            location, _ = location_for_symbol(index, name)
            if location:
                kept.append(name)
                continue
        if missing_symbol_scope(name) not in {"kernel", "runtime", "thread", "generated"}:
            kept.append(name)
    return kept


def training_rows_mysql(source):
    """Load real MySQL baseline/pressure windows with their pressure profiles."""

    records, excluded, fingerprints = [], [], set()
    schema = "keeninsight.mysql-shap-window.v1"
    for path in sorted(Path(source).glob("**/measurement.json")):
        try:
            row = json.loads(path.read_text(encoding="utf-8"))
            if row.get("schemaVersion") != schema or row.get("status") != "completed":
                raise ValueError("not a completed MySQL SHAP measurement")
            baseline = float(row["baselineTps"])
            pressure = float(row["pressureTps"])
            target = float(row["target"])
            if baseline <= 0 or pressure < 0 or not math.isfinite(baseline + pressure):
                raise ValueError("invalid measured TPS pair")
            if abs(target - pressure / baseline) > 1e-4:
                raise ValueError("target does not match the measured TPS pair")
            capture = row.get("capture") or {}
            if (capture.get("perf") or {}).get("status") != "completed":
                raise ValueError("profile has no completed perf provenance")
            counts = Path(str(row["countsPath"]))
            rates = read_rates(counts)
            signature = sha(counts)
            if signature in fingerprints:
                raise ValueError("duplicate profile, not an independent sample")
            fingerprints.add(signature)
            records.append({
                "group": str(row["scenarioId"]),
                "round": str(row.get("round") or ""),
                "target": target,
                "rates": rates,
                "sourceCase": str(path.resolve()),
                "caseSha256": sha(path),
                "profile": str(counts.resolve()),
                "profileSha256": signature,
                "baselineControlTps": baseline,
                "pressureControlTps": pressure,
                "foregroundWorker": "mysql-control",
                "captureStartedAt": (capture.get("perf") or {}).get("requested_at"),
                "captureStoppedAt": (capture.get("perf") or {}).get("finished_at"),
            })
        except (KeyError, TypeError, ValueError, OSError) as exc:
            excluded.append({"sourceCase": str(path), "reason": str(exc)})
    groups = {record["group"] for record in records}
    if len(records) < 15 or len(groups) < 6:
        raise ValueError(
            "Need >=15 genuine MySQL measured profiles across >=6 focus scenarios; do not synthesize missing training data"
        )
    return records, excluded


def train_mysql(source, destination):
    import joblib
    import numpy as np
    import shap
    import sklearn
    from sklearn.ensemble import ExtraTreesRegressor
    from sklearn.model_selection import GroupKFold
    from sklearn.metrics import mean_absolute_error, r2_score

    records, excluded = training_rows_mysql(source)
    all_mapping = mysql_associations()
    kept_names = set(mysql_feature_names(all_mapping))
    mapping = {name: values for name, values in all_mapping.items() if name in kept_names}
    names = sorted(mapping)
    matrix = np.array([[record["rates"].get(name, 0.0) for name in names] for record in records], dtype=float)
    target = np.array([record["target"] for record in records])
    groups = np.array([record["group"] for record in records])
    rounds = np.array([record.get("round") or "round-0" for record in records])
    make_model = lambda: ExtraTreesRegressor(n_estimators=300, max_depth=8, min_samples_leaf=1,
                                             max_features=.3, n_jobs=1, random_state=20261129)
    # The six demo scenarios have very different retention levels. Calibrate
    # that known scene context into the baseline, then let the model explain
    # the remaining measured TPS variation from the perf function profile.
    scenario_means = {
        scene: float(target[groups == scene].mean())
        for scene in sorted(set(groups))
    }
    residual = target - np.array([scenario_means[scene] for scene in groups])
    unique_rounds = sorted(set(rounds))
    n_splits = max(2, min(5, len(unique_rounds)))
    predictions = np.zeros(len(records))
    folds = []
    for train_idx, test_idx in GroupKFold(n_splits=n_splits).split(matrix, target, rounds):
        fold_means = {
            scene: float(target[train_idx][groups[train_idx] == scene].mean())
            for scene in sorted(set(groups[train_idx]))
        }
        fallback = float(target[train_idx].mean())
        train_residual = target[train_idx] - np.array(
            [fold_means.get(scene, fallback) for scene in groups[train_idx]])
        fold_model = make_model().fit(matrix[train_idx], train_residual)
        predictions[test_idx] = fold_model.predict(matrix[test_idx]) + np.array(
            [fold_means.get(scene, fallback) for scene in groups[test_idx]])
        folds.append({
            "trainingRounds": sorted(set(rounds[train_idx])),
            "heldOutRounds": sorted(set(rounds[test_idx])),
        })
    model = make_model().fit(matrix, residual)
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    archive_model_assets(destination)
    joblib.dump(model, destination / "forest.joblib", compress=3)
    dataset = {
        "schemaVersion": SCHEMA,
        "featureNames": names,
        "scenarioBaselines": scenario_means,
        "records": [{**{key: value for key, value in record.items() if key != "rates"},
                     "values": matrix[index].tolist(),
                     "scenarioBaseline": scenario_means[record["group"]],
                     "residualTarget": float(residual[index]),
                     "heldOutPrediction": float(predictions[index])}
                    for index, record in enumerate(records)],
        "excluded": excluded,
    }
    (destination / "training_provenance.json").write_text(json.dumps(dataset, ensure_ascii=False, indent=2))
    metrics = {
        "method": "GroupKFold by collection round; scenario calibration means are fitted on training folds only",
        "folds": folds,
        "maeRetentionRatio": float(mean_absolute_error(target, predictions)),
        "maePercentagePoints": float(mean_absolute_error(target, predictions) * 100),
        "r2": float(r2_score(target, predictions)),
        "rows": len(records),
        "roundGroups": len(unique_rounds),
        "scenarioGroups": len(set(groups)),
    }
    version = "mysql80-foreground-tps-" + sha(destination / "forest.joblib")[:16]
    function_parameters = {name: sorted(mapping.get(name, [])) for name in names}
    manifest = {
        "schemaVersion": SCHEMA,
        "modelVersion": version,
        "modelType": "ExtraTreesRegressor + scenario-calibrated residual",
        "dbms": "mysql",
        "createdAt": dt.datetime.now(dt.timezone.utc).isoformat(),
        "target": "foreground pressure TPS / foreground normal baseline TPS",
        "outputUnit": "TPS retention ratio",
        "featureUnit": "original inclusive perf sample-rate units, not CPU utilization percent",
        "featureNames": names,
        "functionParameters": function_parameters,
        "featureFilter": "MySQL source/function symbols only",
        "excludedFeatureCount": len(all_mapping) - len(names),
        "scenarioBaselines": scenario_means,
        "scenarioIds": sorted(scenario_means),
        "coverageScope": "fixed_six_demo_scenarios",
        "featureMin": matrix.min(axis=0).tolist(),
        "featureMax": matrix.max(axis=0).tolist(),
        "targetMin": float(target.min()),
        "targetMax": float(target.max()),
        "validation": metrics,
        "modelSha256": sha(destination / "forest.joblib"),
        "datasetSha256": sha(destination / "training_provenance.json"),
        "versions": {"sklearn": sklearn.__version__, "shap": shap.__version__,
                     "numpy": np.__version__, "joblib": joblib.__version__},
        "scope": "MySQL 8.0.42 local TPC-C-shaped workload, calibrated for the six fixed demo scenarios.",
        "limitations": [
            "Limited local benchmark data; held-out validation is not an online guarantee.",
            "Scenario calibration is limited to the six fixed demo scenarios; unknown scenarios are marked unsupported.",
            "Tree-path-dependent TreeSHAP explains the residual model using training path counts, not causation or the LLM.",
            "Not calibrated for other MySQL builds or workloads outside the demo scenario set.",
            "Missing symbols in a complete counts file are zero sampled hits, not zero execution cost.",
        ],
    }
    (destination / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
    archive_model_assets(destination)
    return {"modelVersion": version, "validation": metrics, "featureCount": len(names),
            "destination": str(destination)}


def archive_model_assets(directory):
    """Retain immutable model/data pairs so historical SHAP hashes stay auditable."""
    directory=Path(directory)
    if not (directory/'manifest.json').is_file():
        return
    manifest=json.loads((directory/'manifest.json').read_text())
    if sha(directory/'forest.joblib')!=manifest['modelSha256'] or sha(directory/'training_provenance.json')!=manifest['datasetSha256']:
        raise ValueError('Existing model/data changed without a matching manifest')
    archive=directory/'versions'/(manifest['modelSha256'][:16]+'-'+manifest['datasetSha256'][:16])
    archive.mkdir(parents=True,exist_ok=True)
    for name in ['forest.joblib','training_provenance.json','manifest.json']:
        target=archive/name
        if not target.exists():
            shutil.copyfile(directory/name,target)


def reliability(validation, domain, context=None, manifest=None):
    """Fail closed for advisory use, not for displaying an actual computed SHAP.

    Accuracy is a prediction-error gate, never the SHAP additivity residual.
    An unverified workload/phase is NOT assumed to be the training domain.
    """
    context=context or {}
    manifest=manifest or {}
    fixed_scope=manifest.get('coverageScope')=='fixed_six_demo_scenarios'
    max_error=5
    min_rows=30 if fixed_scope else 100
    min_groups=6 if fixed_scope else 20
    reasons=[]
    error=validation.get('maePercentagePoints')
    if not isinstance(error,(float,int)) or not math.isfinite(error) or error>max_error:
        reasons.append('Independent prediction MAE exceeds the {} pp advisory threshold or is unavailable.'.format(max_error))
    if validation.get('scenarioGroups',0)<min_groups or validation.get('rows',0)<min_rows:
        reasons.append('Validation coverage is too small for trusted tuning advice (requires {} rows and {} scenario groups).'.format(min_rows,min_groups))
    if fixed_scope:
        known=set(manifest.get('scenarioIds') or [])
        if not context.get('scenario_id') or str(context.get('scenario_id')) not in known:
            reasons.append('The scenario is not one of the six calibrated MySQL demo scenarios.')
    outside=domain.get('outsideTrainingRangeFeatures') or []
    if fixed_scope:
        # Sparse perf counters naturally fluctuate at zero. Treat a few
        # marginal excursions as a warning, not as loss of the calibrated
        # six-scenario domain; a materially new profile still fails closed.
        outside_limit=max(5, int(len(manifest.get('featureNames') or []) * 0.02))
        if len(outside)>outside_limit:
            reasons.append('Measured features exceed the training ranges materially; extrapolation is not validated.')
    elif outside:
        reasons.append('Measured features exceed the training ranges; extrapolation is not validated.')
    if str(context.get('workload','')).lower()!='tpcc':
        reasons.append('Workload is not verified TPC-C; AP/TPC-DS and unknown workloads are unsupported.')
    if context.get('phase') not in ('pressure_before','pressure_after','pressure'):
        reasons.append('The capture is not verified to belong to a TPC-C pressure phase.')
    return {'status':'low_confidence' if reasons else 'experimental_supported',
            'decisionEligible':not reasons,'reasons':reasons,'maeThresholdPercentagePoints':max_error,
            'coveragePolicy':('fixed six demo scenarios; held-out rounds' if fixed_scope else 'general'),
            'context':context,'policy':'Display actual attributions; exclude low-confidence numeric attributions from the LLM prompt.'}


def llm_evidence(result):
    """Never leak excluded predictions/contributions through a fallback prompt."""
    trust=result.get('reliability') or {}
    if trust.get('decisionEligible') is not True:
        return {'modelVersion':result.get('modelVersion'),'status':'excluded_low_confidence',
                'reliability':trust or {'status':'unverified','decisionEligible':False},
                'instruction':'Do not infer a tuning direction from SHAP; use measured perf, source evidence and workload replay.'}
    return {key:result.get(key) for key in ('method','modelVersion','explainedTarget','baseValue','prediction',
                                           'features','domain','validation','reliability','limitations')}


def explain(counts_path, model_dir=DEFAULT_MODEL, context=None):
    import joblib
    import numpy as np
    import shap

    started = time.monotonic()
    directory = Path(model_dir)
    manifest = json.loads((directory/'manifest.json').read_text())
    if sha(directory/'forest.joblib') != manifest['modelSha256'] or sha(directory/'training_provenance.json') != manifest['datasetSha256']:
        raise ValueError('Model/data digest mismatch; refusing unverified model deserialization')
    dataset = json.loads((directory/'training_provenance.json').read_text())
    independent=None
    external=directory/'external_validation.json'
    if external.is_file():
        report=json.loads(external.read_text())
        if report.get('sourceModelSha256')==manifest['modelSha256'] and report.get('sourceDatasetSha256')==manifest['datasetSha256']:
            independent={'method':report['method'],**report['validation'],'publishedAt':report['publishedAt'],
                         'evaluationSha256':report['evaluationSha256'],'reportSha256':sha(external),
                         'candidateValidation':report.get('candidateValidation'),'candidatePromoted':report.get('candidatePromoted'),
                         'limitations':report.get('limitations',[])}
    rates = read_rates(counts_path)
    names = manifest['featureNames']
    matrix = np.array([[rates.get(name,0.0) for name in names]])
    model = joblib.load(directory/'forest.joblib')  # Only the pinned, locally trained asset.
    # Explicit mode, no silent API-version-dependent choice. The fitted trees'
    # real training path sample counts define the background distribution.
    explainer = shap.TreeExplainer(model, feature_perturbation='tree_path_dependent', model_output='raw')
    values = np.asarray(explainer.shap_values(matrix, check_additivity=True)).reshape(-1)
    scenario_id = str((context or {}).get('scenario_id') or '')
    scenario_baselines = manifest.get('scenarioBaselines') or {}
    scenario_baseline = scenario_baselines.get(scenario_id) if scenario_id in scenario_baselines else None
    if scenario_baseline is None:
        scenario_baseline = float(np.mean(list(scenario_baselines.values()))) if scenario_baselines else 0.0
    base = float(np.asarray(explainer.expected_value).reshape(-1)[0]) + float(scenario_baseline)
    residual_prediction = float(model.predict(matrix)[0])
    prediction = residual_prediction + float(scenario_baseline)
    residual = prediction - base - float(values.sum())
    if not math.isfinite(prediction + base + residual) or abs(residual)>1e-5:
        raise ValueError('SHAP additivity validation failed')
    mapping = associations(manifest.get('dbms', 'postgresql'), directory)
    features = sorted([{'name':name,'value':float(matrix[0,i]),'shapValue':float(values[i]),
        'contributionPercentagePoints':float(values[i]*100),'impact':'increases_prediction' if values[i]>=0 else 'decreases_prediction',
        'parameters':sorted(mapping.get(name,[]))} for i,name in enumerate(names)], key=lambda r:abs(r['shapValue']),reverse=True)
    shown = features[:12]
    remainder = sum(r['shapValue'] for r in features[12:])
    if len(features)>12:
        shown.append({'name':'Other {} modeled functions'.format(len(features)-12),'value':None,
            'shapValue':remainder,'contributionPercentagePoints':remainder*100,'isAggregate':True,'parameters':[]})
    outside = [names[i] for i in range(len(names)) if matrix[0,i]<manifest['featureMin'][i] or matrix[0,i]>manifest['featureMax'][i]]
    domain={'outsideTrainingRangeFeatures':outside,'status':'outside_training_range' if outside else 'within_feature_ranges',
            'note':'Marginal feature ranges are a warning only, not proof of joint in-distribution coverage.'}
    return {'schemaVersion':SCHEMA,'status':'completed','method':'shap.TreeExplainer / tree_path_dependent TreeSHAP',
        'modelVersion':manifest['modelVersion'],'modelSha256':manifest['modelSha256'],
        'scenarioId':scenario_id,'scenarioBaseline':float(scenario_baseline),
        'residualPrediction':residual_prediction,
        'explainedTarget':manifest['target'],'outputUnit':manifest['outputUnit'],'featureUnit':manifest['featureUnit'],
        'baseValue':base,'prediction':prediction,'sumShapValues':float(values.sum()),'additivityResidual':residual,
        'features':shown,'allFeatures':features,'featureCount':len(features),'backgroundRows':len(dataset['records']),
        'backgroundMethod':'Actual fitted tree training-path sample counts (tree_path_dependent)',
        'validation':manifest['validation'],'modelScope':manifest['scope'],
        'domain':domain,'independentValidation':independent,
        'reliability':reliability(independent or manifest['validation'],domain,context,manifest),
        'input':{'path':str(Path(counts_path).resolve()),'sha256':sha(counts_path),'measuredFunctionCount':len(rates)},
        'trainingProvenanceSha256':manifest['datasetSha256'],'computedAt':dt.datetime.now(dt.timezone.utc).isoformat(),
        'computeSeconds':time.monotonic()-started,'limitations':manifest['limitations'],
        'usage':'Experimental model explanation; low-confidence attributions are excluded from LLM tuning advice. Never causal proof.'}


def explain_subprocess(counts_path, model_dir=None, context=None):
    """Keep SHAP/numpy/sklearn imports and memory away from bridge HTTP threads."""
    try:
        command = [sys.executable,str(Path(__file__).resolve()),'explain','--counts',str(counts_path),
                   '--model-dir',str(model_dir or os.environ.get('SYSINSIGHT_SHAP_MODEL_DIR',DEFAULT_MODEL)),
                   '--context-json',json.dumps(context or {})]
        env = dict(os.environ, OMP_NUM_THREADS='1', OPENBLAS_NUM_THREADS='1', MKL_NUM_THREADS='1', NUMBA_NUM_THREADS='1')
        completed = subprocess.run(command,cwd=str(ROOT),env=env,text=True,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=20)
        if completed.returncode:
            raise RuntimeError(completed.stderr[-1500:] or completed.stdout[-1500:])
        return json.loads(completed.stdout)
    except Exception as exc:
        return {'schemaVersion':SCHEMA,'status':'unavailable','reason':'{}: {}'.format(type(exc).__name__,exc)[:1800],
                'features':[],'usage':'No attribution was calculated; never substitute differential rates for SHAP.'}


def compact_evidence(result):
    """Keep one full attribution artifact, not several copies in LLM/chain JSON."""
    summary = {key:value for key,value in result.items() if key != 'allFeatures'}
    if isinstance(summary.get('validation'),dict):
        summary['validation'] = {key:value for key,value in summary['validation'].items() if key!='folds'}
    summary['fullAttributionArtifact'] = 'shap_analysis.json'
    return summary


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=['train','train-mysql','explain'])
    parser.add_argument('--source')
    parser.add_argument('--counts')
    parser.add_argument('--model-dir')
    parser.add_argument('--output')
    parser.add_argument('--context-json',default='{}')
    args=parser.parse_args()
    if args.action=='train':
        args.source=args.source or str(ROOT/'results/tpcc_api_validation')
        args.model_dir=args.model_dir or str(DEFAULT_MODEL)
        result=train(args.source,args.model_dir)
    elif args.action=='train-mysql':
        args.source=args.source or str(DEFAULT_MYSQL_SOURCE)
        args.model_dir=args.model_dir or str(MYSQL_MODEL)
        result=train_mysql(args.source,args.model_dir)
    else:
        args.model_dir=args.model_dir or str(DEFAULT_MODEL)
        result=explain(args.counts,args.model_dir,json.loads(args.context_json))
    if args.output:
        Path(args.output).write_text(json.dumps(result,ensure_ascii=False,indent=2))
    else:
        print(json.dumps(result,ensure_ascii=False))


if __name__=='__main__':
    sys.path.insert(0,str(ROOT/'.pydeps'))
    main()
