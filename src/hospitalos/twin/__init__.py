"""Dynamic digital twin anchored on pseudonymized stay records, trained with SDPO.

Chain: raw stay export (partner enclave) -> keyed pseudonymization -> calibration and
augmentation -> structural twin with common random numbers -> counterfactual feedback
-> Self-Distillation Policy Optimization -> paired offline evaluation.

Research prototype: twin counterfactuals hold under the twin's structural assumptions only.
No result of this package is a causal effect identified on a real hospital.
"""
