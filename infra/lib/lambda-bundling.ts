import { execFileSync } from "node:child_process";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { AssetHashType, DockerImage } from "aws-cdk-lib";
import * as lambda from "aws-cdk-lib/aws-lambda";

const EXCLUDED_DIR_NAMES = new Set([
  "tests",
  "__pycache__",
  ".pytest_cache",
  ".mypy_cache",
  ".ruff_cache",
]);

function copyFilteredDir(srcDir: string, destDir: string): void {
  fs.mkdirSync(destDir, { recursive: true });
  for (const entry of fs.readdirSync(srcDir, { withFileTypes: true })) {
    if (entry.isDirectory()) {
      if (EXCLUDED_DIR_NAMES.has(entry.name)) {
        continue;
      }
      copyFilteredDir(
        path.join(srcDir, entry.name),
        path.join(destDir, entry.name),
      );
    } else if (entry.isFile()) {
      if (entry.name.endsWith(".pyc") || entry.name.endsWith(".pyo")) {
        continue;
      }
      fs.copyFileSync(
        path.join(srcDir, entry.name),
        path.join(destDir, entry.name),
      );
    }
  }
}

function isEnoent(err: unknown): boolean {
  return (
    typeof err === "object" &&
    err !== null &&
    "code" in err &&
    (err as { code?: unknown }).code === "ENOENT"
  );
}

function installRuntimeDepsLocally(repoRoot: string, outputDir: string): boolean {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "pr-triage-bundle-"));
  const requirementsPath = path.join(tmpDir, "requirements.txt");

  try {
    execFileSync(
      "uv",
      [
        "export",
        "--frozen",
        "--no-dev",
        "--no-emit-project",
        "--no-editable",
        "--no-hashes",
        "-o",
        requirementsPath,
      ],
      { cwd: repoRoot, stdio: "inherit" },
    );

    const requirements = fs.readFileSync(requirementsPath, "utf8").trim();
    if (requirements.length > 0) {
      execFileSync(
        "uv",
        [
          "pip",
          "install",
          "--python-platform",
          "x86_64-manylinux2014",
          "--python-version",
          "3.12",
          "--only-binary",
          ":all:",
          "--target",
          outputDir,
          "-r",
          requirementsPath,
        ],
        { cwd: repoRoot, stdio: "inherit" },
      );
    }
    return true;
  } catch (err: unknown) {
    if (isEnoent(err)) {
      return false;
    }
    throw err;
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
}

/**
 * Bundles the Python Lambda deployment package while preserving the top-level
 * `worker/` package directory (and `prompts/` when present) so that
 * `worker.<module>.handler` resolves identically in local pytest and AWS Lambda.
 *
 * Installs AL2023-compatible Python 3.12 runtime dependencies from `uv.lock`
 * by default via local `uv` (falling back to Docker if `uv` is unavailable or
 * `CDK_DOCKER_BUNDLE=1` is set). Skips dependency installation only during
 * Vitest runs (`VITEST=true`) or when `CDK_SKIP_DEPS_BUNDLE=1` is set.
 */
export function createWorkerCode(repoRoot: string): lambda.Code {
  return lambda.Code.fromAsset(repoRoot, {
    assetHashType: AssetHashType.OUTPUT,
    bundling: {
      image: DockerImage.fromRegistry("ghcr.io/astral-sh/uv:python3.12-bookworm-slim"),
      environment: {
        UV_CACHE_DIR: "/tmp/uv-cache",
      },
      command: [
        "bash",
        "-c",
        [
          "uv export --frozen --no-dev --no-emit-project --no-editable --no-hashes -o /tmp/requirements.txt",
          "uv pip install --python-platform x86_64-manylinux2014 --python-version 3.12 --only-binary :all: --target /asset-output -r /tmp/requirements.txt",
          "cp -r /asset-input/worker /asset-output/worker",
          "rm -rf /asset-output/worker/tests",
          "find /asset-output/worker -type d \\( -name __pycache__ -o -name '.pytest_cache' -o -name '.mypy_cache' -o -name '.ruff_cache' \\) -exec rm -rf {} +",
          "if [ -d /asset-input/prompts ]; then cp -r /asset-input/prompts /asset-output/prompts; fi",
        ].join(" && "),
      ],
      local: {
        tryBundle(outputDir: string): boolean {
          if (process.env["CDK_DOCKER_BUNDLE"] === "1") {
            return false;
          }

          const skipDeps =
            process.env["VITEST"] === "true" ||
            process.env["CDK_SKIP_DEPS_BUNDLE"] === "1";

          if (!skipDeps) {
            const installed = installRuntimeDepsLocally(repoRoot, outputDir);
            if (!installed) {
              return false;
            }
          }

          const workerSrc = path.join(repoRoot, "worker");
          if (!fs.existsSync(workerSrc)) {
            throw new Error(`Worker source directory not found: ${workerSrc}`);
          }
          copyFilteredDir(workerSrc, path.join(outputDir, "worker"));

          const promptsSrc = path.join(repoRoot, "prompts");
          if (fs.existsSync(promptsSrc)) {
            copyFilteredDir(promptsSrc, path.join(outputDir, "prompts"));
          }
          return true;
        },
      },
    },
  });
}
