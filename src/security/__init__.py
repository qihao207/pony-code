"""Public permissions, independent of low-level path/worker imports."""
__all__=["PermissionChecker","PermissionManager","Mode"]


def __getattr__(name):
    if name in __all__:
        from .permission import PermissionChecker,Mode
        return {"PermissionChecker":PermissionChecker,"PermissionManager":PermissionChecker,"Mode":Mode}[name]
    raise AttributeError(name)
