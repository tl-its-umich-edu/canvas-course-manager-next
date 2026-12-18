## Canvas Course Manager

### Overview

The application is primarily written in [TypeScript](https://www.typescriptlang.org/)
and makes use of the [React framework](https://reactjs.org/) for the client and
the [Django framework](https://www.djangoproject.com/) for the backend.

### Configuration

#### Application

Configuration for the project is currently managed using environment variables.
Docker handles the setting of key-value pairs in `docker-compose.yml`,
through the `environment` block and by consuming a `.env` file.
Docker will expect to find a `.env` file at the ${HOME}/secrets/ccm/.env directory.

This repository includes in the `config` directory a `.env.sample` template file for `.env`,
with the expected keys provided. Comments above each key describe what the value is used for,
and in some cases, indicate that the key-value pair is optional.


### Development

#### Installation and usage

Once you have fully configured the application (see the **Configuration** section above),
you can use the following steps to build and run the application using Docker.

1. Build a development image for the web application.
    ```
    docker compose build
    ```

2. Start up the server and webpack for development.
    ```
    docker compose up
    ```

3. Access the client by launching the tool from a Canvas course in your browser of choice.
4. Then the app in development should be accessible on http://localhost:4001/

Use `^C` to stop the container and `docker-compose down` to remove the last used image from staging.

### Debugging using VS Code
There are launch settings in this project for debugging both tests and the backend in VS Code. The ports 5678 and 5679 are opened by docker-compose for debugging. 

After you start up the application 1 port is opened by default in 5678 to debug the backend. You can go into the debugger panel and launch CCM Django to connect to this.

To debug tests, it's easiest to just change the DEBUG_REMOTE_PORT on the command line to a different address and connect to that with port 5679. So for example you would run.

`docker exec -it ccm_web /bin/bash -c  "DEBUGPY_WAIT_FOR_DEBUGGER=True DEBUGPY_ENABLE=TRUE DEBUGPY_REMOTE_PORT=5679 ./manage.py test"`

It will wait for the debugger to attach for tests to run, and once you attach it will startup. 

#### Debugging Django Q tasks
Background tasks (`backend/ccm/background_tasks/`) run in separate Django Q worker processes, so the CCM Django config on 5678 does not hit breakpoints in them. In dev mode the qcluster is started under debugpy on port 5680; launch CCM Django Q to connect. Each cluster process shows up as a child debug session, and the task breakpoints hit in a worker session.

- Set `Q_CLUSTER_WORKERS=1` in your `.env` to reduce the number of child sessions.
- A worker paused longer than `Q_CLUSTER_TIMEOUT` (15 minutes by default) is killed; raise it in your `.env` for long debugging sessions.
- Saving a Python file restarts the qcluster and drops the debug session, so re-attach afterwards.

### CCM Documentation
GitHub Pages is used for hosting the CCM feature documentation,
and files are placed and served from the `docs` directory.

#### Testing locally

In order to test documentation changes locally, follow the steps below:
1. Navigate to the `docs` directory.
    ```
    cd docs
    ```
2. Start up the documentation testing server with Docker:
    ```
    docker compose -f docker-compose-gh-pages.yml up`
    ```
    
GitHub follows Jekyll structure for deploying.
See [here](https://docs.github.com/en/pages/setting-up-a-github-pages-site-with-jekyll/testing-your-github-pages-site-locally-with-jekyll)
for more info.

### LTI configuration


Explicit steps for setting up CCM in a development environment.

##### Start local ngrok server

1. Start an ngrok/loophole instance for the application, which will run on port 4001.
   `ngrok http 4001` or `loophole http 4001 --hostname=<your-hostname>
2. Make note of the hostname of the ngrok instance for use later.  The hostname may be found in the console output or it can be obtained from the ngrok API.  For example, if `jq` is installed, use the command:
   `curl --silent http://127.0.0.1:4040/api/tunnels | jq -r '.tunnels[0].public_url'`
   ***Note:*** Get only the hostname, not the `http`/`https` scheme prefix.

##### Create LTI configuration file

3. Create an LTI key JSON file, based on the sample provided.
   `cp config/lti_dev_key_sample.json lti_dev_key.json`
4. Edit the new `lti_dev_key.json` file to add or replace settings from the sample.  Replace all occurrences of `{ccm_app_hostname}` with the ngrok/loophole hostname copied in the earlier step.
5. Also in `lti_dev_key.json` replace `<uuid>` with 1233.

##### Configure Canvas LTI key

6. Go to Canvas "Developer Keys" management page available from the "Admin" page for your account.  Click the button for "+ Developer Key", then "+ LTI Key".
7. When the "Key Settings" modal appears, select "Paste JSON" from the "Method" menu in the "Configure" section.  Then copy the contents of `config/lti_dev_key.json` and paste it into the "LTI 1.3 Configuration" field.
8. *Recommended:* Enter a name for the application in the "Key Name" field and an email address in the "Owner Email" field.
9. Click the "Save" button. This will create a new LTI Registration with client_id. `Copy the client_id`
10. Go To the `Settings` option from the Admin page --> Apps --> VIew App Configuration --> +App --> Choose Configuration type `By Client_id` --> Paste the client_id from Step 8
11. Copy the Deployment_id by searching for the LTI tool you just added to the Canvas, Click setting button next it and right `click copy 'Deployment Id'`
12. Run this command `docker exec -it ccm_web python manage.py rotate_keys`. This will create the Private and Public key for LTI
13. Managing LTI registration to Tool: The LTI registration is completely handled from the Django Admin Console, so we need `UUID` from LTI Tool and `Client_id` and `Deployment_id` from the Canvas. So the Commandline option will help you in various use cases to set up LTI registration.  Please note *Issuer* and *Auth domain names* are different. For example, configuration in Canvas Test takes these values: `issuer=canvas.test.instructure.com` then `Auth URL=sso.test.canvaslms.com`. 
LTI registration with Canvas Dev: If you're using a Canvas dev instance (http://umich-dev.instructure.com/), then set `issuer=canvas.instructure.com` and `Auth URL=sso.canvaslms.com` when running the LTI management command 
    1. Creating new LTI registration. This will generate  UUID now go to your Tool Canvas LTI Registration and copy this UUID in OpenID Connect Initiation Url after /init/ inplace of /1233/
    ```sh 
    docker exec -it ccm_web python manage.py manage_lti_key --action=create --client_id=<client_id> --deployment_id=<deployment_id> --name=<name-given-in-tool>
    ```
       
    2. Incase of Canvas Prod sync wiped out your LTI tool configuration but you still have existing LTI configuration in you local Database and just simply want to update the client_id and deployment_id follow the steps Step 3-10 get Client_id and Deployment_id and after use the command below to update based the LTI registration id in the table `lti_tool_ltiregistration`
     ```sh
     docker exec -it ccm_web python manage.py manage_lti_key --action=update --client_id=17700000000000200 --id=18 --deployment_id=1233:12334
     ```
      where id=18 is the Database Id in the table `lti_tool_ltiregistration` where you want to update client_id.
    3. Simply want to get the UUID based on the client_id 
    ```sh 
    docker exec -it ccm_web python manage.py manage_lti_key --action=get --client_id=17700000000000200
    ```
    UUID is stored in the Database looks like and alpha numeric number without dashes, but LTI tool expects UUID with dashes. This is slight detail you can't simply copy/paste the UUID from Database.
14. The CommandLine option might be only once during the Non-prod Deployment but for locally development you might repeat. 
15. The app has redis caching and `ccm_redis` container should we running with `docker compose up`. To test if redis connection is working
    ```sh
        docker exec -it ccm_web /code/manage.py shell
        #the above command open a command prompt and type below statement and it should return test_value
        from django.core.cache import cache; cache.set('test_key', 'test_value', timeout=60);cache.get('test_key')
    ```
16. Grant yourself admin access by updating the `auth_user` table and setting `is_staff` to 1. Optionally, you can also set `is_superuser` to 1. Currently, only enabling the `is_staff` permission will grant access to the Admin console.

##### Configure Canvas API key

12. Go to Canvas "Developer Keys" management available from the "Admin" page for your account. Click the button for "+ Developer Key", then "+ API Key".
13. Enter a name in the "Key Name" field.  
    > 💡 The name of this key is used as the title and in the body of
    > the authorization dialog box shown to the user.  Be sure to pick
    > a meaningful name for this key.  For example, name it "Canvas
    > Course Manager", **_NOT_** "CCM API key".
14. In the "Redirect URIs" field, enter:
     `https://{ccm_app_hostname}/oauth/oauth-callback`
     Where `{ccm_app_hostname}` is the ngrok hostname copied earlier (in step 2).
     ***Note:*** Do ***NOT*** use the "Redirect URI (Legacy)" field.
15. Enable the "Enforce Scopes" option, "Allow Include Parameters", then add all scopes needed by the application (i.e., those listed in `backend/ccm/canvas_scopes.py`).
16. Click the "Save" button.
17. Copy the ID number of the API key created in Canvas. The ID is the long number shown in the "Details" column of the "Developer Keys" page. It usually looks like "`17700000000000nnn`".
18. Click the "Show Key" button underneath the ID located in step 16, and copy the secret that appears in the dialog. 
19. Go to `.env` file, Add the API client Id to CANVAS_OAUTH_CLIENT_ID and Secret from step 18 to CANVAS_OAUTH_CLIENT_SECRET and CANVAS_OAUTH_CANVAS_DOMAIN with canvas instance without https://
20. Click the "ON" part of the switch in the "State" column of your API key, so that it has a green background.

### Django Queue
1. The Add U-M user feature is run as a background task, and we are supporting up to 5000 Enrollments
2. We are using [Django ORM](https://django-q2.readthedocs.io/en/master/brokers.html#django-orm) is set a default message Broker.
3. Django admin can be used for tracking Successful, Failed, Queued, Scheduled Tasks
    1. Apart from Django admin, CLI can be used for [tracking](https://django-q2.readthedocs.io/en/master/monitor.html) as well:
        ```
        python manage.py qinfo
        ```
4. The following environment variables can be set to configure Django Q background task processing
    1. `Q_CLUSTER_WORKERS` - Number of worker processes (default: 4)
    2. `Q_CLUSTER_TIMEOUT` - Task execution timeout in seconds (default: 900, i.e., 15 minutes)
    3. `Q_CLUSTER_RETRY` - Retry interval in seconds for failed tasks (default: 1800, i.e., 30 minutes)
    4. `Q_CLUSTER_BULK` - Sets the number of messages each cluster tries to get from the broker per call.
    5. `Q_CLUSTER_MAX_ATTEMPTS` - Maximum number of retry attempts for a task after failure (default: 1)


### Email Configuration
1. CCM will be sending emails for 2 features Add UM User and Add Non-UM User. We will be using [ITS Authenticated SMTP](https://documentation.its.umich.edu/authenticated-smtp?check_logged_in=1) service for sending email in Prod.
2. With ITS Authenticated SMTP, you can send email from locally as well. Please checkout more details about configuration from `.env.sample`.
3. For both features Add UM user and Non-UM user, email is sent as background process.
    
  

#### Unit Testing
The goal is to implement tests for the project's major components, focusing on critical functionality rather than achieving 100% code coverage. When testing a specific feature or file, create a test_*.py file in the /tests/ directory. Instead of making real-time database calls, use the unittest.mock module, including patch and MagicMock, to simulate calls with mock data. See above debugging section for how to debug test cases

1. Running all
`docker exec -it ccm_web python manage.py test`
2. Testing test cases from on a file
`docker exec -it ccm_web python manage.py test backend.tests.<name-of-file-without-dotpy>`
   1. for example, `docker exec -it ccm_web python manage.py test backend.tests.test_utils`
3. Testing single unit test 
`docker exec -it ccm_web python manage.py test backend.tests.<name-of-file-without-dotpy>.<Name-of-test-class>.<unit-test-name-with-dopy>`
   1. for example, `docker exec -it ccm_web python manage.py test backend.tests.test_course_api_handler.CanvasCourseAPIHandlerTests.test_handle_canvas_api_exception_invalid_access_token`

#### Linting the client
The client uses ESLint 9 with the config in `ccm_web/eslint.config.js`. It checks TypeScript and React code in `client/src` and `webpack`, including type-aware rules, and enforces the existing style (no semicolons, single quotes, 2-space indent, and comma-separated single-line types). Run these from `ccm_web/`:

1. Lint and list problems
`npx eslint client/src webpack`
2. Fix style problems automatically
`npx eslint client/src webpack --fix`
3. Type-check the project
`npx tsc --noEmit -p .`

In VS Code, the ESLint extension reads the same config through the `eslint.workingDirectories` setting in `.vscode/settings.json`. After changing the config, restart the ESLint server so VS Code picks up the new rules:

1. Open the command palette (Cmd+Shift+P).
2. Run **ESLint: Restart ESLint Server**.

If the errors still look out of date, run **Developer: Reload Window** from the same palette.


#### Deploying to GitHub Pages

To deploy the latest changes to the GitHub Pages site, follow the steps below:
1. Go to the CCM repository, then click "Settings" and then "Pages".
2. Choose the branch to deploy from, and then specify the `docs` folder.
3. Click "Save", which will begin a deployment. (It will take a few seconds, and only 10 builds are allowed per hour.)
4. Once the site has been published, navigate to `https://{your_account}.github.io/canvas-course-manager-next`,
replacing `{your_account}` with your GitHub user or organization name, to view the content.

See [here](https://docs.github.com/en/pages/setting-up-a-github-pages-site-with-jekyll/creating-a-github-pages-site-with-jekyll) for more info about this process.


## GitHub Action
1. The [GitHub action](https://docs.github.com/en/actions/quickstart) configuration in [/.github/workflows/ccm.yml](../.github/workflows/ccm.yml) uses Dockerfile to build the app, then pushes the image to the [GitHub container registry (GHCR)](https://docs.github.com/en/packages/working-with-a-github-packages-registry/working-with-the-container-registry).
2. The action is triggered whenever a commit is made to the `main` branch.  E.g., when a pull request is merged to `main`.
3. OpenShift projects can periodically pull this image from GHCR.  Configure only **_NON-PRODUCTION_** CCM projects to pull the image…
    ```sh
    oc tag ghcr.io/tl-its-umich-edu/canvas-course-manager-next:main canvas-course-manager-next:main --scheduled --reference-policy=local
    ```
    See the OpenShift documentation "[Managing image streams: Configuring periodic importing of image stream tags](https://docs.openshift.com/container-platform/4.11/openshift_images/image-streams-manage.html#images-imagestream-import_image-streams-managing)" for details.

    `reference-policy=local` : If you want to instruct OpenShift Container Platform to always fetch the tagged image from the [integrated registry](https://docs.openshift.com/container-platform/4.11/openshift_images/managing_images/tagging-images.html#images-add-tags-to-imagestreams_tagging-images)

