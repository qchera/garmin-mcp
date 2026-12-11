"""Shaping of raw Garmin JSON into compact tool output.

Future responsibility: trim the large raw responses from Garmin Connect to the fields a model
needs. For strength activities, each exercise set becomes: order, exercise, reps, weight (kg),
duration and rest.
"""
