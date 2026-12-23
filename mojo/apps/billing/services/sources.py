"""A project's own lines on the invoices that subscriptions make, such as usage.

    from mojo.apps import billing
    billing.add_line_source(usage_lines)        # in AppConfig.ready

`source(account, day, periods)` returns lines as `create_invoice` takes them. `day` is
the billing date, and each period has a `subscription`, a `start` and an `end`, its first
day without. It runs under the account lock, so it only reads the project's own tables.
It may be asked for one bill several times and must give the same lines each time.
This module is loaded with the app itself, so it imports no models.
"""
from objict import objict

_sources = []


def add_line_source(source):
    _sources.append(source)


def remove(source):
    _sources.remove(source)


def lines(account, day, made):
    """What every source adds to a bill with the subscription lines `made`."""
    periods = [objict(subscription=line.subscription, start=line.period_start, end=line.period_end)
               for line in made]
    return [line for source in _sources for line in source(account, day, periods) or ()]
