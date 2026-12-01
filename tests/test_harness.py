def test_script_loads(dbx):
    assert dbx.VERSION == "2.2"
    assert callable(dbx.main)
