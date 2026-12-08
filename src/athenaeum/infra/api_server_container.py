"""
APIServerContainerConstruct - Lambda container image-based API server deployment.

This construct creates:
- Lambda function using Docker container images (supports PyTorch, up to 10GB)
- API Gateway REST API with CORS support
- S3 bucket for storing the vector index
- Proper IAM roles and permissions

This is the recommended deployment method for Athenaeum as it supports the full
dependency stack including PyTorch and sentence-transformers for embeddings.
"""

from pathlib import Path

from aws_cdk import (
    Duration,
    RemovalPolicy,
    Size,
)
from aws_cdk import (
    aws_apigateway as apigateway,
)
from aws_cdk import (
    aws_certificatemanager as acm,
)
from aws_cdk import (
    aws_lambda as lambda_,
)
from aws_cdk import (
    aws_logs as logs,
)
from aws_cdk import (
    aws_s3 as s3,
)
from aws_cdk import (
    aws_s3_deployment as s3deploy,
)
from constructs import Construct


class APIServerContainerConstruct(Construct):
    """
    Complete API server deployment using Lambda container images.

    This construct sets up everything needed to run an Athenaeum API server:
    - FastAPI Lambda function in Docker container (supports PyTorch)
    - REST API with CORS
    - S3 bucket for the vector index
    - Environment variables for configuration
    - CloudWatch logs

    Container images support up to 10GB, allowing PyTorch and all ML dependencies.

    Example:
        ```python
        from athenaeum.infra import APIServerContainerConstruct

        # Create API server with container
        server = APIServerContainerConstruct(
            self, "Server",
            dockerfile_path="/path/to/Dockerfile",
            index_path="/path/to/index",
            environment={
                "OPENAI_API_KEY": "...",
            },
        )

        # Outputs
        CfnOutput(self, "ApiUrl", value=server.api_url)
        ```
    """

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        dockerfile_path: str | None = None,
        docker_build_context: str | None = None,
        index_path: str | None = None,
        environment: dict | None = None,
        memory_size: int = 2048,
        ephemeral_storage_size: int = 512,
        timeout: Duration = Duration.minutes(5),
        log_retention: logs.RetentionDays = logs.RetentionDays.ONE_WEEK,
        cors_allow_origins: list[str] | None = None,
        custom_domain_name: str | None = None,
        certificate_arn: str | None = None,
        streaming: bool = False,
        gateway_cors: bool = True,
        throttle: tuple[float, int] | None = None,
        **kwargs,
    ) -> None:
        """
        Create an API server deployment using Docker container images.

        Args:
            scope: CDK scope
            construct_id: Construct ID
            dockerfile_path: Path to Dockerfile (default: athenaeum/examples/deployment/Dockerfile)
            docker_build_context: Path to Docker build context (default: athenaeum root)
            index_path: Path to vector index directory (creates S3 bucket if provided, or None to bake into image)
            environment: Environment variables for Lambda
            memory_size: Lambda memory in MB (recommend 2048+)
            ephemeral_storage_size: Ephemeral storage in MB
            timeout: Lambda timeout
            log_retention: CloudWatch log retention
            cors_allow_origins: CORS allowed origins (default: ["*"])
            custom_domain_name: Optional custom domain name for API Gateway (e.g., "api.example.com")
            certificate_arn: ACM certificate ARN for custom domain (required if custom_domain_name is provided)
            streaming: Stream responses through API Gateway (Lambda response streaming, Lambda Web
                Adapter in response_stream mode); also lifts API Gateway's 29-second limit
            throttle: (requests per second, burst) for the whole API stage
            gateway_cors: Answer CORS preflight requests in API Gateway. Turn off when the app
                handles CORS itself: API Gateway's preflight answers with the first allowed origin
                whatever the request's origin, so it breaks a list of several.
        """
        if cors_allow_origins is None:
            cors_allow_origins = ["*"]
        super().__init__(scope, construct_id, **kwargs)

        # Default Dockerfile and build context paths
        if dockerfile_path is None or docker_build_context is None:
            # Try to find athenaeum source directory
            # For file:// installs, look in the installed package's parent directories
            import importlib.metadata

            import athenaeum

            athenaeum_pkg_dir = Path(athenaeum.__file__).parent

            # Try to find the actual source directory
            # Method 1: Check if we're in development (src layout)
            if (
                athenaeum_pkg_dir.parent.name == "src"
                and (athenaeum_pkg_dir.parent.parent / "examples").exists()
            ):
                athenaeum_root = athenaeum_pkg_dir.parent.parent
            # Method 2: Check parent directories for examples/
            elif (athenaeum_pkg_dir.parent / "examples").exists():
                athenaeum_root = athenaeum_pkg_dir.parent
            elif (athenaeum_pkg_dir.parent.parent / "examples").exists():
                athenaeum_root = athenaeum_pkg_dir.parent.parent
            elif (athenaeum_pkg_dir.parent.parent.parent / "examples").exists():
                athenaeum_root = athenaeum_pkg_dir.parent.parent.parent
            # Method 3: Try to get from package metadata (for file:// installs)
            else:
                try:
                    dist = importlib.metadata.distribution("athenaeum")
                    # For file:// installs via uv, check ../../athenaeum from site-packages
                    site_packages = Path(dist._path).parent.parent  # type: ignore[attr-defined]
                    potential_root = site_packages.parent.parent.parent / "athenaeum"
                    if (potential_root / "examples").exists():
                        athenaeum_root = potential_root
                    else:
                        raise RuntimeError("Cannot find athenaeum root with examples/")
                except Exception as e:
                    raise RuntimeError(
                        f"Could not find athenaeum examples directory. "
                        f"Package is at {athenaeum_pkg_dir}. "
                        f"Please provide explicit dockerfile_path and docker_build_context parameters. "
                        f"Error: {e}"
                    ) from e

            if dockerfile_path is None:
                dockerfile_path = str(athenaeum_root / "examples" / "deployment" / "Dockerfile")
            if docker_build_context is None:
                docker_build_context = str(athenaeum_root)

        # Create S3 bucket for index if path provided
        self.index_bucket = None
        if index_path:
            self.index_bucket = s3.Bucket(
                self,
                "IndexBucket",
                removal_policy=RemovalPolicy.RETAIN,
                encryption=s3.BucketEncryption.S3_MANAGED,
                block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            )

            # Deploy index to S3
            s3deploy.BucketDeployment(
                self,
                "IndexDeployment",
                sources=[s3deploy.Source.asset(index_path)],
                destination_bucket=self.index_bucket,
                destination_key_prefix="index/",
            )

        # Prepare environment variables
        env_vars = {
            "PORT": "8080",
            # Buffered unless streaming: API Gateway then invokes the function with response
            # streaming, which the adapter must answer in response_stream mode.
            "AWS_LWA_INVOKE_MODE": "response_stream" if streaming else "buffered",
            # Strip /prod prefix from API Gateway requests
            "AWS_LWA_REMOVE_BASE_PATH": "/prod",
        }
        if self.index_bucket:
            env_vars["INDEX_BUCKET"] = self.index_bucket.bucket_name
            env_vars["INDEX_KEY"] = "index/"
        if environment:
            env_vars.update(environment)

        # Create Lambda function from Docker image
        self.function = lambda_.DockerImageFunction(
            self,
            "Function",
            code=lambda_.DockerImageCode.from_image_asset(
                directory=docker_build_context,
                file=str(Path(dockerfile_path).relative_to(docker_build_context)),
            ),
            memory_size=memory_size,
            ephemeral_storage_size=Size.mebibytes(ephemeral_storage_size),
            timeout=timeout,
            environment=env_vars,
            log_retention=log_retention,
        )

        # Grant S3 read permissions if bucket exists
        if self.index_bucket:
            self.index_bucket.grant_read(self.function)

        # Create API Gateway for REST endpoints
        # Note: API Gateway requires a stage name, defaults to "prod" if not specified
        # Custom domains can map to any stage, but the stage must exist
        self.api = apigateway.LambdaRestApi(
            self,
            "Api",
            handler=self.function,
            proxy=True,
            integration_options=apigateway.LambdaIntegrationOptions(
                response_transfer_mode=apigateway.ResponseTransferMode.STREAM,
                timeout=timeout,  # streamed responses may run past 29 seconds
            )
            if streaming
            else None,
            deploy_options=apigateway.StageOptions(
                stage_name="prod",  # Standard stage name (custom domain maps to root path)
                throttling_rate_limit=throttle[0] if throttle else None,
                throttling_burst_limit=throttle[1] if throttle else None,
            ),
            default_cors_preflight_options=apigateway.CorsOptions(
                allow_origins=cors_allow_origins,
                allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
                allow_headers=["*"],  # Allow all headers for preflight
                allow_credentials=True,
            )
            if gateway_cors
            else None,
        )

        # CDK names the API deployment from its methods, and some changes (dropping the preflight
        # methods, a new streaming mode) leave the name as it was, so the stage keeps serving the
        # old deployment. Naming it from these settings too makes any change publish a new one.
        assert self.api.latest_deployment is not None  # LambdaRestApi deploys by default
        self.api.latest_deployment.add_to_logical_id(
            {
                "streaming": streaming,
                "gateway_cors": gateway_cors,
                "cors_allow_origins": sorted(cors_allow_origins),
            }
        )

        # Create Lambda Function URL for SSE endpoint (supports streaming)
        # Function URLs don't have the 30-second timeout limitation of API Gateway
        self.function_url = self.function.add_function_url(
            auth_type=lambda_.FunctionUrlAuthType.NONE,
            cors=lambda_.FunctionUrlCorsOptions(
                allowed_origins=cors_allow_origins,
                allowed_methods=[lambda_.HttpMethod.ALL],
                allowed_headers=["*"],
            ),
            invoke_mode=lambda_.InvokeMode.RESPONSE_STREAM,  # Enable streaming for SSE
        )

        # Set up custom domain if provided
        if custom_domain_name:
            if not certificate_arn:
                raise ValueError("certificate_arn is required when custom_domain_name is provided")

            # Import the certificate
            certificate = acm.Certificate.from_certificate_arn(self, "Certificate", certificate_arn)

            # Create custom domain with REGIONAL endpoint (simpler, cheaper for low-traffic apps)
            # REGIONAL = DNS points directly to API Gateway (no CloudFront)
            # EDGE = DNS points to CloudFront distribution (adds caching layer, costs more)
            domain = apigateway.DomainName(
                self,
                "CustomDomain",
                domain_name=custom_domain_name,
                certificate=certificate,
                endpoint_type=apigateway.EndpointType.REGIONAL,
            )

            # Map the custom domain to the API with empty base path
            # This maps: custom-domain.com/* -> api-gateway.com/STAGE/*
            # The stage name is "prod" (CDK converts "" to "prod")
            # So we need the API to NOT have /prod in its paths for this to work at root
            domain.add_base_path_mapping(
                self.api,
                base_path="",  # Empty base path = root of custom domain
                stage=self.api.deployment_stage,  # Points to the "prod" stage
            )

            # Store the custom domain and regional domain name for DNS
            # REGIONAL endpoint: DNS CNAME points to domain.domain_name_alias_domain_name
            # This is the API Gateway regional endpoint (e.g., d-abc123.execute-api.us-east-1.amazonaws.com)
            self.custom_domain_name: str | None = custom_domain_name
            self.regional_domain_name: str | None = domain.domain_name_alias_domain_name
            self.api_url = f"https://{custom_domain_name}"
        else:
            self.custom_domain_name = None
            self.regional_domain_name = None
            self.api_url = self.api.url

        # Store Function URL for SSE endpoint
        self.sse_url = self.function_url.url

        # Outputs
        self.function_name = self.function.function_name
