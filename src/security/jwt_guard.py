import os
from datetime import datetime
from jose import jwt


def _require_secret() -> str:
    """Return the deployment-provided JWT secret; never use a source default."""
    value = (os.getenv("SECRET_KEY") or "").strip()
    if not value:
        raise RuntimeError(
            "SECRET_KEY is not set. Configure it in the environment; "
            "EVA will not sign tokens with a built-in secret."
        )
    return value


ALGORITHM = "HS256"


class JWTGuard:

    # CREATE TOKEN
    def generate_token(

        self,
        user_id,
        role="user"
    ):

        payload = {

            "user_id": user_id,

            "role": role,

            "created_at": str(datetime.utcnow())
        }

        token = jwt.encode(

            payload,

            _require_secret(),

            algorithm=ALGORITHM
        )

        return token

    # VERIFY TOKEN
    def verify_token(

        self,
        token
    ):

        try:

            decoded = jwt.decode(

                token,

                _require_secret(),

                algorithms=[ALGORITHM]
            )

            return {

                "valid": True,

                "data": decoded
            }

        except Exception as error:

            return {

                "valid": False,

                "message": str(error)
            }


# TEST
if __name__ == "__main__":

    auth = JWTGuard()

    token = auth.generate_token(

        "admin",

        "super_admin"
    )

    print(token)

    result = auth.verify_token(
        token
    )

    print(result)
