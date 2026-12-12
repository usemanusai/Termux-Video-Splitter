"""Screen Timeline: change-driven screen capture for Termux.

Records the phone screen through ADB or root, keeps one screenshot per real
screen change, logs touches and idle gaps with millisecond timestamps, ships
the results to configurable destinations and writes a self-describing bundle
that any AI agent can read without further context.
"""

__version__ = "1.0.0"
BUNDLE_SCHEMA = "screen-timeline/1"
