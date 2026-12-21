import httpx
import yaml

from wireloom.cli import main
from wireloom.sources.rss import adapter as rss


def test_youtube_scaffold_picks_up_new_uploads_once(tmp_path, monkeypatch, capsys):
    project = tmp_path / "videos"
    assert main(["new", str(project), "--plugin", "wireloom.sources.youtube", "-s", "youtube"]) == 0
    config = yaml.safe_load((project / "wireloom.yaml").read_text(encoding="utf-8"))
    assert config["plugins"] == ["wireloom.sources.youtube"]
    channel_id = config["sources"]["youtube"]["options"]["channel_id"]
    capsys.readouterr()

    videos = {"old": "First upload"}

    def handle(request):
        assert str(request.url) == f"https://www.youtube.com/xml/feeds/videos.xml?channel_id={channel_id}"
        entries = "".join(f"""
          <entry>
            <id>yt:video:{video_id}</id>
            <title>{title}</title>
            <link rel="alternate" href="https://www.youtube.com/watch?v={video_id}"/>
            <published>2026-12-19T12:00:00+00:00</published>
          </entry>
        """ for video_id, title in videos.items())
        return httpx.Response(200, headers={"Content-Type": "application/atom+xml"}, text=f"""
            <feed xmlns="http://www.w3.org/2005/Atom">{entries}</feed>
        """)

    monkeypatch.setattr(rss, "open_client", lambda _: httpx.AsyncClient(transport=httpx.MockTransport(handle)))
    assert main(["run", str(project)]) == 0
    assert "First upload (https://www.youtube.com/watch?v=old)" in capsys.readouterr().out

    videos["old"] = "Updated title"
    videos["new"] = "New upload"
    assert main(["run", str(project)]) == 0
    output = capsys.readouterr().out
    assert "New upload (https://www.youtube.com/watch?v=new)" in output
    assert "Updated title" not in output

    assert main(["run", str(project)]) == 0
    assert capsys.readouterr().out == ""
