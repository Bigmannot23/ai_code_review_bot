# Pull request review prototype

The Python review script collects a code diff, requests model feedback and includes a function for posting a comment to a pull request.

[review.py](review.py) separates collecting a diff, generating a review and posting the result. Inspect each step before reuse. Unapproved changes or confidential content should never be submitted to a model or posted to a repository.

## What is included

The [configuration tests](tests/test_config.py) check the configuration and the presence of the script. The [Conda workflow](../.github/workflows/python-package-conda.yml) does not set up automatic review comments. The archive does not demonstrate speed or defect reductions.

[Project overview](../README.md)
