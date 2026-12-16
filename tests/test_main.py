import pytest

from file_sentinel.main import main


def test_main(capsys: pytest.CaptureFixture[str]) -> None:
    main()
    assert "Hello from file_sentinel!" in capsys.readouterr().out
