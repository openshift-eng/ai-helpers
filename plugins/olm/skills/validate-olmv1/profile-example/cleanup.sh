#!/bin/bash
# Extra cleanup before the ClusterExtension is deleted. Exit 0 = ok.
set -uo pipefail

oc delete sample/cluster -n sample-system --ignore-not-found --wait --timeout=180s
