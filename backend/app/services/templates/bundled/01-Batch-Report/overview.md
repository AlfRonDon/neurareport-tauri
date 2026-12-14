# 01-Batch-Report

One block per batch: batch no/date/start/stop/duration/shift/recipe, material rows (bin, set/achieved, error), totals. Source views: neuract__FEED_BATCH_WIDE (from BATCH_START_STOP, NAMES, RECIPE_SETPOINTS, RECIPE_PROCESS_VARIABLES). Filters: Recipe code, Shift No.

Requires the views from provision/provision_views.py on the plant DB.
