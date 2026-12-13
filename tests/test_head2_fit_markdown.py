from hydra_aci.heads.head2_compiler import AXTreeCompiler

def test_axtree_fit_markdown():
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
                        "role": "generic",
                        "name": "", # Should be pruned
                        "children": [
                            {
                                "role": "button",
                                "name": "Submit",
                                "disabled": True,
                                "children": []
                            }
                        ]
                    },
                    {
                        "role": "group",
                        "name": "", # Should be pruned
                        "children": []
                    }
                ]
            }
        ]
    }
    
    raw_md = compiler.to_markdown(mock_tree, fit=False)
    fit_md = compiler.to_markdown(mock_tree, fit=True)
    
    # Fit markdown should not include the empty group
    assert "group" in raw_md
    assert "group" not in fit_md
    
    # Both should include the interactable elements
    assert "- [textbox] \"Username\"" in fit_md
    assert "- [button] \"Submit\"" in fit_md
    assert "- [heading] \"Welcome\"" in fit_md
