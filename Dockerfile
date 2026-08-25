# Container image for the sticker-OCR pilot Lambda (Step 3 of the AWS
# migration). AWS's own Lambda base image, so the runtime matches what
# Lambda actually executes against (Amazon Linux + the Lambda Runtime
# Interface Client) rather than a generic Python image.
FROM public.ecr.aws/lambda/python:3.12

# Third-party deps used across drive_poll.py / preprocess.py /
# claude_sticker_reader.py. openpyxl is included in addition to the
# originally-requested package list: claude_sticker_reader.py imports it
# unconditionally (for the results_claude.xlsx export), so omitting it
# would make the image fail at import time with ModuleNotFoundError the
# moment lambda_handler.py imports that module -- not something a build
# failure would catch, only a real invocation would.
RUN pip install --no-cache-dir \
    opencv-python-headless \
    numpy \
    boto3 \
    google-api-python-client \
    google-auth \
    anthropic \
    openpyxl

# Copy only the project's own .py files (not COPY . .) so nothing else in
# the project directory -- local ledger JSON files, results_claude.csv/.xlsx,
# and in particular service_account_key.json, which is no longer used now
# that credentials come from Secrets Manager -- ever ends up baked into the
# image.
COPY *.py ${LAMBDA_TASK_ROOT}/

# Lambda's container runtime calls <module>.<handler_function>.
CMD ["lambda_handler.lambda_handler"]
