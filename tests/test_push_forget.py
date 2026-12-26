"""``python -m firmwatch push-forget`` removes one phone by the start of its token."""

from fieldkit import push
from firmwatch import __main__ as cli
from test_app import env  # noqa: F401  # pylint: disable=unused-import


def test_push_forget_removes_the_one_phone_that_fits(env, capsys):  # noqa: F811
    _s, db, _state = env
    first, twin, other = "ab" * 32, "ab" * 4 + "ef" * 28, "cd" * 32
    for phone in (first, twin, other):
        push.register(db, phone, "production")

    def forget(device):
        code = cli.main(["push-forget", device])
        kept = {r["token"] for r in db.all("SELECT token FROM fk_devices")}
        return code, capsys.readouterr().out.splitlines(), kept

    for device, why in [
        ("abababab", "2 phones start with that"),
        ("ffff", "no phone starts with that"),
        ("", "no device given"),
    ]:
        code, said, kept = forget(device)
        assert code == 1 and len(said) == 1 and why in said[0]
        assert kept == {first, twin, other}
    assert forget("cdcdcdcd") == (0, ["removed"], {first, twin})
