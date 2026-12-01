#!/usr/bin/env bash
# Un Rollout Paused no prueba que su AnalysisRun haya sido aprobado.
analysis_decision() {
  case "$2" in
    Failed|Error) echo failed;;
    Inconclusive) echo inconclusive;;
    Successful)
      case "$1" in Paused|Healthy) echo successful;; *) echo pending;; esac;;
    *) echo pending;;
  esac
}
