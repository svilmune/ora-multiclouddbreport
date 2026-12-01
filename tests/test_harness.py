def test_script_loads(dbx):
    assert dbx.VERSION == "3.0.dev0"
    assert callable(dbx.main)
