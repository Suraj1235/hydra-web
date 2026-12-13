from hydra_aci.heads.head2_compiler import AXTreeCompiler

def test_axtree_to_markdown():
    compiler = AXTreeCompiler()
    
    mock_tree = {
        "role": "RootWebArea",
        "name": "Test Page",
        "children": [
            {
                "role": "heading",
                "name": "Welcome",
                "children": []
            },
            {
                "role": "generic",
                "name": "",
                "children": [
                    {
                        "role": "textbox",
                        "name": "Username",
                        "placeholder": "Enter username",
                        "focused": True,
                        "children": []
                    },
                    {
                        "role": "button",
                        "name": "Submit",
                        "disabled": True,
                        "children": []
                    }
                ]
            }
        ]
    }
    
    md = compiler.to_markdown(mock_tree)
    
    assert "- [heading] \"Welcome\"" in md
    assert "- [textbox] \"Username\" (placeholder: Enter username, focused: True)" in md
    assert "- [button] \"Submit\" (disabled: True)" in md
    # Make sure root/generic are skipped
    assert "RootWebArea" not in md
    assert "generic" not in md
