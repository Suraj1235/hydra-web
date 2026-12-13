import pytest
from unittest import mock
from hydra_aci.heads.head5_camouflage import BiometricCamouflage

@pytest.mark.asyncio
async def test_adaptive_locate_fuzzy_logic():
    camouflage = BiometricCamouflage()
    
    mock_page = mock.AsyncMock()
    mock_handle = mock.AsyncMock()
    mock_element = mock.AsyncMock()
    mock_handle.as_element = mock.Mock(return_value=mock_element)
    mock_page.evaluate_handle.return_value = mock_handle
    mock_page.evaluate.return_value = True  # is_element = True
    
    # We can't easily test JS execution natively in pytest without playwright, 
    # but we can verify the method passes the right target string to the browser.
    result = await camouflage.adaptive_locate(mock_page, "Submit Order Now", "button")
    
    assert result == mock_element
    
    # Verify the JS injected includes our scoring logic for word overlap
    call_args = mock_page.evaluate_handle.call_args[0]
    js_code = call_args[0]
    assert "* 40" in js_code
