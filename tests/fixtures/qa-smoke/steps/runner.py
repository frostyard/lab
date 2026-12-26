import os

from behave import given


@given("the variant is floe")
def check_variant(context):
    assert os.environ.get("SNOSI_VARIANT") == "floe"


@given("a check fails")
def fail_check(context):
    raise AssertionError("intentional fixture failure")
