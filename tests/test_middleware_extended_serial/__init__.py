TESTIT = {
    # These tests patch the shared settings singleton, the bearer handler cache,
    # the route table and Django settings around in-process calls, which is
    # unsafe under the parallel default tier (maestro item #1839).
    "requires_apps": ["mojo.apps.account"],
    "requires_extra": ["extended"],
    "serial": True,
}
