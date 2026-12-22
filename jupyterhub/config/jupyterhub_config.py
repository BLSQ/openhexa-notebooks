import asyncio
import functools
import hmac
import os

import requests
from jupyterhub.auth import Authenticator
from jupyterhub.handlers import BaseHandler, LogoutHandler
from jupyterhub.utils import new_token
from tornado import web

# Documentation of this file: https://jupyterhub.readthedocs.io/en/stable/reference/config-reference.html

# Must match the app's SESSION_COOKIE_NAME / CSRF_COOKIE_NAME, which differ between
# environments sharing a parent cookie domain.
SESSION_COOKIE_NAME = os.environ.get("SESSION_COOKIE_NAME", "sessionid")
CSRF_COOKIE_NAME = os.environ.get("CSRF_COOKIE_NAME", "csrftoken")
END_SESSION_TIMEOUT = 10


def hub_proof(purpose):
    """Proves to the app that the hub is asking, not the user's browser.

    Derived from the API token rather than the token itself, which would give control over the hub if it leaked, and
    from the purpose, so that it only allows one action. Must match the app's is_hub_request().
    """
    return hmac.new(
        os.environ["HUB_API_TOKEN"].encode(), purpose.encode(), "sha256"
    ).hexdigest()


# Custom authentication code to be mounted when running the hub (using hub.extraFiles in z2jh mode, or COPY / volumes
# with Docker if working locally). Could be moved to a module (Pypi / Github), but this would require maintaining
# our own z2jh hub image, as it is not possible to install additional libraries without doing so.
class AppAuthenticator(Authenticator):
    """This custom authenticator class uses the cookies set by the app component to authenticate, using a HTTP endpoint
    in the app component.

    In addition to authenticating the user, the app component also sends credentials (STS tokens
    for AWS S3 access for example). These credentials will be stored using Jupyterhub auth_state, and set as
    environment variables on the spawner.

    These credentials are only valid for a few hours. There is no way to update environment variables on a running
    single-user server, so to mitigate the issue, we will:

    - Make sure that fresh credentials are regenerated when spawning a single-user server
    - Force shutdowns of single-user servers when the user logs out, so that, for the overzealous user that works on
      the same server for 10+ hours without interruption, logging out can be used as an escape hatch to restart her
      server with newly-generated credentials

    """

    def get_handlers(self, app):
        return [
            (r"/login", AppAuthenticatorLoginHandler),
            (r"/logout", AppAuthenticatorLogoutHandler),
        ]

    async def _app_request(self, url, handler, extra_headers=None, **extra):
        loop = asyncio.get_running_loop()
        try:
            cookies = {
                SESSION_COOKIE_NAME: handler.cookies[SESSION_COOKIE_NAME].value,
                CSRF_COOKIE_NAME: handler.cookies[CSRF_COOKIE_NAME].value,
            }
        except KeyError:
            self.log.warning("Missing cookies")
            raise ValueError("Unexpected")

        headers = {
            "X-CSRFToken": handler.cookies[CSRF_COOKIE_NAME].value,
            "Referer": f"{handler.request.protocol}://{handler.request.host}",
            **(extra_headers or {}),
        }
        try:
            # We need to avoid blocking calls here, otherwise the whole Tornado loop is blocked and cannot process
            # other requests
            response = await loop.run_in_executor(
                None,
                functools.partial(
                    requests.post, url, cookies=cookies, headers=headers, **extra
                ),
            )
        except requests.RequestException as e:
            self.log.error(f"Error when calling {url} ({e})")
            raise ValueError("Unexpected")

        if response.status_code != 200:
            self.log.error(
                f"Non-200 response when calling {url} ({response.status_code})"
            )
            raise ValueError("Unexpected")
        return response.json()

    async def authenticate(self, handler, data):
        """Authenticate with the app component using the app cookies. We won't need to use the data argument, as
        the cookies are accessible on the handler itself."""
        try:
            authentication_data = await self._app_request(
                os.environ["AUTHENTICATION_URL"], handler
            )
        except ValueError as e:
            self.log.warning(f"Error when authenticating ({e})")
            return None

        return {
            "name": authentication_data["username"],
        }

    async def pre_spawn_start(self, user, spawner):
        """Before spawning a single-user server, we ask the app for the credentials of the workspace (the server
        name) and set them as environment variables on the spawner."""
        # A server without a name is not tied to a workspace. It used to be the OpenHEXA legacy server, started
        # with the default image and every legacy bucket of the user; links without a workspace ended up there.
        if spawner.name == "":
            message = "Notebooks can only be opened from an OpenHEXA workspace."
            # 403 and not 404: the hub's 404 page does not show a message. And jupyterhub_message, because the
            # hub otherwise replaces the message of a failed spawn with "Failed to start your server".
            error = web.HTTPError(403, message)
            error.jupyterhub_message = message
            raise error

        credentials_data = await self._app_request(
            os.environ["WORKSPACE_CREDENTIALS_URL"],
            spawner.handler,
            data={"workspace": spawner.name},
            extra_headers={"X-Hub-Token": hub_proof("workspace-credentials")},
        )

        # Let's use the hash generated on the app side
        spawner.pod_name = f"jupyter-{credentials_data['notebooks_server_hash']}"

        # SET DOCKER IMAGE
        if credentials_data.get("image") is not None:
            self.log.info(f"Using custom image: {credentials_data['image']}")
            spawner.image = credentials_data["image"]

        # Disable persistent storage in workspaces
        # Remove the volumes that start with prefix `volume-`
        # Example:
        # c.KubeSpawner.volumes = {
        #     "02-group-beta": {
        #         'name': 'volumes-beta',
        #         ...
        #     },
        #     ...
        # }
        self.log.info(f"Spawner.volumes: {spawner.volumes}")
        if spawner.volumes:
            self.log.info(f"Spawner.volume_mounts: {spawner.volume_mounts}")
            filtered_volumes = {
                key: config
                for key, config in spawner.volumes.items()
                if not config.get("name").startswith("volume-")
            }
            filtered_volume_mounts = {
                key: config
                for key, config in spawner.volume_mounts.items()
                if not config.get("name").startswith("volume-")
            }

            spawner.volumes = filtered_volumes
            spawner.volume_mounts = filtered_volume_mounts
            spawner.storage_pvc_ensure = False
            spawner.pvc_name = None

        if credentials_data["env"].get("WORKSPACE_STORAGE_ENGINE") == "local":
            mount_path = credentials_data["env"]["WORKSPACE_STORAGE_MOUNT_PATH"]
            spawner.mounts = [
                {
                    "type": "bind",
                    "source": mount_path,
                    "target": "/home/jovyan/workspace",
                    "read_only": False,
                }
            ]

        # Double the brackets to avoid the KubeSpawner to interpret them as placeholders (cfr https://github.com/jupyterhub/kubespawner/pull/642)
        if c.JupyterHub.spawner_class == "dockerspawner.DockerSpawner":
            extra_env = credentials_data["env"]
        else:
            extra_env = {
                key: value.replace("{", "{{").replace("}", "}}")
                for key, value in credentials_data["env"].items()
            }
        spawner.environment.update(
            {
                **extra_env,
                "HEXA_SERVER_URL": os.environ["HEXA_SERVER_URL"],
                "HEXA_WORKSPACE": spawner.name,
            }
        )

    async def post_spawn_stop(self, user, spawner):
        """Tell the app that a server stopped, so that the token it was given stops working.

        Sends the token when the hub still has it, so that a late call cannot end the session of the next start. It is
        lost when the hub restarts, and the app then ends the session of the user in the workspace. Never raises: the
        app also expires tokens on its own.
        """
        url = os.environ.get("NOTEBOOK_SESSION_END_URL")
        if not url or spawner.name == "":
            return

        data = {"username": user.name, "workspace": spawner.name}
        token = spawner.environment.get("HEXA_TOKEN")
        if token:
            data["token"] = token

        loop = asyncio.get_running_loop()
        try:
            # Not blocking the Tornado loop, as in _app_request()
            response = await loop.run_in_executor(
                None,
                functools.partial(
                    requests.post,
                    url,
                    data=data,
                    headers={"X-Hub-Token": hub_proof("notebook-session-end")},
                    timeout=END_SESSION_TIMEOUT,
                ),
            )
            response.raise_for_status()
        except requests.RequestException as e:
            self.log.error(f"Could not end the notebook session of {spawner.name} for {user.name} ({e})")


class AppAuthenticatorLoginHandler(BaseHandler):
    """This login handler directly triggers a login operation, that will use AppAuthenticator.authenticate()."""

    async def get(self):
        user = await self.login_user({})

        if user is None:
            raise web.HTTPError(401, "Your user could not be authenticated")

        return self.redirect(self.get_next_url(user))


class AppAuthenticatorLogoutHandler(LogoutHandler):
    # To logout the user from openhexa also on jupyterhub, the logout
    # from openhexa will send us here, after jupyterhub logout the
    # the user, this endpoint will redirect to the login page of openhexa
    # TODO: use API https://github.com/jupyterhub/jupyterhub/issues/3688)

    async def get(self):
        # Authenticate the user using the app's session and CSRF cookies
        authenticated = await self.authenticate({})
        user = None
        if authenticated:
            user = self.find_user(authenticated["name"])
        # We override the _jupyterhub_user attribute to make sure that the logout operation will be performed
        self._jupyterhub_user = user

        # Call the default handler that will shut down servers if set in config
        response = await super().get()

        # If we had a user, we set a new cookie_id to force a new login
        # We have to do this because the default behavior of JupyterHub is to
        # clear the session cookie on the client side but not updates the
        # cookie_id in the database
        # Since we call this endpoint from openhexa-app, we cannot clear the cookie
        # on the client side (they are on different domains)
        if user:
            self.log.info(f"Logging out user {user}")
            user.cookie_id = new_token()
            self.db.add(user)
            self.db.commit()
            self.log.info(f"User {user.name} logged out")

        return response

    async def render_logout_page(self):
        redirect_url = os.environ["LOGOUT_REDIRECT_URL"]
        return self.redirect(redirect_url, permanent=False)


# Authentication configuration
c.JupyterHub.authenticator_class = AppAuthenticator
# We use auth state to store user credentials
c.Authenticator.enable_auth_state = True  # TODO: we might want to remove this
# See AppAuthenticator.pre_spawn_start() and AppAuthenticator.post_spawn_stop() for details
c.Authenticator.refresh_pre_spawn = True  # TODO: might not be necessary, check
# Will shut down single-user servers on logout, which can be useful in our case to regenerate fresh credentials
# (As our login is automatic, logging out will trigger an immediate login, so logging out results in
# restarting a single-user server with fresh credentials)
c.JupyterHub.shutdown_on_logout = True

# Allow every user who can successfully authenticate to access JupyterHub.
# https://jupyterhub.readthedocs.io/en/stable/reference/api/auth.html#jupyterhub.auth.Authenticator.allow_all
c.Authenticator.allow_all = True

# Use Jupyterlab by default
c.Spawner.default_url = "/lab"

# Allow hub to be embedded in an iframe
c.JupyterHub.tornado_settings.update(
    {"headers": {"Content-Security-Policy": os.environ["CONTENT_SECURITY_POLICY"]}}
)

# Named servers
c.JupyterHub.allow_named_servers = True

# Services
c.JupyterHub.services.append(
    {
        # give the token a name
        "name": "service-api",
        "api_token": os.environ["HUB_API_TOKEN"],
    },
)
c.JupyterHub.load_roles.append(
    {
        "name": "api-role",
        "scopes": ["admin:users", "admin:servers"],
        "services": [
            "service-api",
        ],
    }
)

# Set additional labels on pods (useful for monitoring & billing)
c.KubeSpawner.extra_labels = {"hexa-workspace": "{unescaped_servername}"}
