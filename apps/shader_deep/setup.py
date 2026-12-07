"""为 wheel 构建提供独立的暂存目录."""

from pathlib import Path
from tempfile import TemporaryDirectory

from setuptools import setup
from setuptools.command.bdist_wheel import bdist_wheel


class IsolatedWheel(bdist_wheel):
    """普通 wheel 构建只收集本轮生成的文件."""

    def run(self) -> None:
        """让复制和安装阶段共用新的构建目录."""
        if self.skip_build:
            super().run()
            return
        # Setuptools 会增量复制到 build/lib, 源码已删除的文件仍可能留在那里.
        with TemporaryDirectory(prefix="shader-deep-wheel-") as directory:
            build = self.reinitialize_command("build", reinit_subcommands=True)
            build.build_base = directory
            self.bdist_dir = str(Path(directory) / "wheel")
            super().run()


if __name__ == "__main__":
    setup(cmdclass={"bdist_wheel": IsolatedWheel})
