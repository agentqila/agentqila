"""AgentCore Gateway REQUEST interceptor Lambda: AgentQila's tool check on every MCP tools/call.

Handler: interceptor_lambda.lambda_handler. Environment (Lambda configuration): CC_URL, CC_CLIENT_ID, CC_WORKSPACE, and
CC_CLIENT_SECRET fetched from Secrets Manager at cold start (below), never stored in the function configuration.
"""
import os

import boto3

from context_compiler.cloud_agentcore import load_secret_env
from context_compiler.cloud_gateway_hooks import request_interceptor

if os.environ.get("CC_SECRET_ID"):
    load_secret_env(boto3.client("secretsmanager"), os.environ["CC_SECRET_ID"], {"CC_CLIENT_SECRET": "client_secret"})

lambda_handler = request_interceptor()   # refuses every tools/call until CC_URL and a credential are set
